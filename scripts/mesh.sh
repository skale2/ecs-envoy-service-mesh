# shellcheck shell=bash
# Command-line client for the mesh API. Works in bash and zsh.
#
#   source scripts/mesh.sh
#   mesh help
#
# Needs awscurl and credentials for the account the mesh is in. The API
# endpoint is read from the mesh stack's outputs on first use and exported as
# MESH_API, so later commands skip the lookup; set it yourself to skip it
# entirely, or set MESH_STACK if the stack has another name. Every command
# exports AWS_REGION=us-west-2 (or MESH_REGION, if set).

_MESH_USAGE='mesh create <name> [demo|perf|<image-uri>] [--tasks N] [--port N] [--nlb|--alb] [--no-wait]
mesh scale  <name> <tasks> [--no-wait]
mesh list
mesh get    <name>
mesh delete <name>
mesh exec   <name> <command...>

mesh load create <target> <tps> [--delay MS] [--resp BYTES] [--req BYTES] [--path P] [--no-wait]
mesh load list
mesh load get    <target>
mesh load watch  <target>
mesh load delete <target>

  demo     the sample app (default)
  perf     Fortio, which honours the --delay and --resp a load test asks for
  --tasks  up to 200; the fleet adds instances when tasks do not fit
  --nlb    no Envoy sidecar: the service gets an NLB of its own, to compare against
  --alb    the same, with an ALB, which balances per request as the mesh does
  <tps>    up to 1,000,000; split across as many load tasks as it takes
  --path   a route like /forward/b/c loads a chain: target -> b -> c'

# Look up the API URL once and export it. This has to run in the caller's own
# shell: inside $(...) or a pipeline the assignment would be made in a
# subshell and vanish, which is why mesh() calls it directly.
_mesh_resolve_api() {
  [ -n "${MESH_API:-}" ] && return 0
  local url
  url=$(aws cloudformation describe-stacks \
    --stack-name "${MESH_STACK:-DemoEnvoyServiceMesh}" \
    --query "Stacks[0].Outputs[?contains(OutputKey,'ServiceApiEndpoint')].OutputValue | [0]" \
    --output text) || return 1
  case "$url" in
    https://*) export MESH_API="$url" ;;
    *) echo "mesh: no API endpoint output on stack ${MESH_STACK:-DemoEnvoyServiceMesh}" >&2; return 1 ;;
  esac
}

# _mesh_request <method> <path> [json-body]
_mesh_request() {
  local api="${MESH_API%/}"
  if [ -n "${3:-}" ]; then
    awscurl --service execute-api --region "$AWS_REGION" -X "$1" -d "$3" "$api$2"
  else
    awscurl --service execute-api --region "$AWS_REGION" -X "$1" "$api$2"
  fi
}

# A JSON object from key/value pairs, leaving out empty values.
_mesh_json() {
  python3 -c 'import json, sys
a = sys.argv[1:]
print(json.dumps({k: v for k, v in zip(a[::2], a[1::2]) if v != ""}))' "$@"
}

# Pretty-print a response, failing if the API reported an error.
_mesh_pretty() {
  python3 -c 'import json, sys
s = sys.stdin.read()
try:
    d = json.loads(s)
except ValueError:
    sys.exit(s)
print(json.dumps(d, indent=2))
if isinstance(d, dict) and ("error" in d or "message" in d):
    sys.exit(1)'
}

# A load test as a table. $1: print the header (1 or 0). $2: show only
# windows after this timestamp.
_mesh_load_table() {
  python3 -c 'import json, sys
d = json.load(sys.stdin)
if "windows" not in d:
    sys.exit("mesh: " + str(d.get("error") or d.get("message") or d))
row = "  {:9} {:>9} {:>9} {:>9} {:>9} {:>9} {:>7} {:>6}"
if sys.argv[1] == "1":
    d.setdefault("tasks", 1)
    print("{service} -> {target}  {tps} TPS on {tasks} tasks  delay {delayMs}ms  req {requestBytes}B  resp {responseBytes}B  {path}  {status}".format(**d))
    print(row.format("window", "achieved", "p50", "p90", "p99", "p99.9", "errors", "tasks"))
for w in d["windows"]:
    if w["at"] > sys.argv[2]:
        ms = ["{}ms".format(w[k]) for k in ("p50Ms", "p90Ms", "p99Ms", "p999Ms")]
        print(row.format(w["at"][11:19], w["achievedTps"], *ms, w["errors"], w.get("tasks", 1)))' "$1" "${2:-}"
}

# _mesh_wait <what> <check...>: run the check every 5s until it succeeds.
_mesh_wait() {
  local what="$1" start
  shift
  start=$(date +%s)
  printf 'waiting for %s' "$what" >&2
  until "$@"; do
    if [ $(( $(date +%s) - start )) -ge "${MESH_WAIT_TIMEOUT:-300}" ]; then
      echo ' timed out' >&2
      return 1
    fi
    printf . >&2
    sleep 5
  done
  echo " done ($(( $(date +%s) - start ))s)" >&2
}

# Settled once the service is READY or FAILED; CREATING and UPDATING are on their way.
_mesh_service_settled() {
  _mesh_request GET "/services/$1" 2>/dev/null | grep -qE '"status": "(READY|FAILED)"'
}

# Fails, saying why, if the create failed or the change rolled back. The API
# clears a service's reason when a change starts, so a reason now is this one's.
_mesh_service_outcome() {
  _mesh_request GET "/services/$1" 2>/dev/null | python3 -c 'import json, sys
s = json.load(sys.stdin)
if s.get("status") == "FAILED" or s.get("reason"):
    print("mesh: %s is %s: %s" % (s["name"], s["status"], s.get("reason") or "no reason given"), file=sys.stderr)
    sys.exit(1)'
}

# Done once the service runs exactly $2 tasks.
_mesh_service_scaled() {
  _mesh_request GET "/services/$1" 2>/dev/null | python3 -c 'import json, sys
t = json.load(sys.stdin).get("tasks") or {}
sys.exit(0 if t.get("desired") == t.get("running") == int(sys.argv[1]) else 1)' "$2"
}

# Done waiting once results arrive, or once there's no point: a failed stack
# will never produce any.
_mesh_load_settled() {
  _mesh_request GET "/load/$1" 2>/dev/null | grep -qE '"achievedTps"|"status": "FAILED"'
}

mesh() {
  local cmd="${1:-help}"
  [ $# -gt 0 ] && shift

  # The mesh lives in one region; pin it so every aws/awscurl call agrees.
  export AWS_REGION="${MESH_REGION:-us-west-2}"
  case "$cmd" in
    help|-h|--help) echo "$_MESH_USAGE"; return 0 ;;
    *) _mesh_resolve_api || return 1 ;;
  esac

  case "$cmd" in
    create)
      local name="${1:?usage: mesh create <name> [demo|perf|<image-uri>] [--tasks N] [--port N] [--nlb|--alb] [--no-wait]}"
      local image="" tasks="" port="" proxy="" wait=1
      shift
      while [ $# -gt 0 ]; do
        case "$1" in
          --tasks) tasks="$2"; shift 2 ;;
          --port) port="$2"; shift 2 ;;
          --nlb) proxy=nlb; shift ;;
          --alb) proxy=alb; shift ;;
          --no-wait) wait=0; shift ;;
          -*) echo "mesh create: unknown option $1" >&2; return 2 ;;
          *) image="$1"; shift ;;
        esac
      done
      local out
      out=$(_mesh_request POST "/services/$name" "$(_mesh_json image "$image" tasks "$tasks" port "$port" proxy "$proxy")")
      printf '%s\n' "$out" | _mesh_pretty || return 1
      # Nothing changed, so there is nothing to wait for, and any reason on
      # the service is an earlier change's.
      case "$out" in *'"UNCHANGED"'*) wait=0 ;; esac
      [ "$wait" = 0 ] || { _mesh_wait "$name" _mesh_service_settled "$name" && _mesh_service_outcome "$name"; }
      ;;

    scale)
      local usage='usage: mesh scale <name> <tasks> [--no-wait]'
      local name="${1:?$usage}" tasks="${2:?$usage}"
      _mesh_request PATCH "/services/$name" "$(_mesh_json tasks "$tasks")" | _mesh_pretty || return 1
      # New instances, when the fleet has to grow, take a few minutes to join.
      [ "${3:-}" = --no-wait ] || MESH_WAIT_TIMEOUT="${MESH_WAIT_TIMEOUT:-900}" \
        _mesh_wait "$name to run $tasks tasks" _mesh_service_scaled "$name" "$tasks"
      ;;

    list)   _mesh_request GET /services | _mesh_pretty ;;
    get)    _mesh_request GET "/services/${1:?usage: mesh get <name>}" | _mesh_pretty ;;
    delete) _mesh_request DELETE "/services/${1:?usage: mesh delete <name>}" | _mesh_pretty ;;

    exec)
      local name="${1:?usage: mesh exec <name> <command...>}"
      shift
      [ $# -gt 0 ] || { echo "usage: mesh exec <name> <command...>" >&2; return 2; }
      # Print the command's own output and return its exit code, so it
      # behaves like running the command locally.
      _mesh_request POST "/services/$name/execute" "$(_mesh_json command "$*")" | python3 -c 'import json, sys
d = json.load(sys.stdin)
if "exitCode" not in d:
    sys.exit("mesh exec: " + str(d.get("error") or d.get("message") or d))
for stream, text in ((sys.stdout, d["stdout"]), (sys.stderr, d["stderr"])):
    stream.write(text if not text or text.endswith("\n") else text + "\n")
sys.exit(d["exitCode"] or 0)'
      ;;

    load)
      local sub="${1:-}"
      [ $# -gt 0 ] && shift
      case "$sub" in
        create)
          local usage='usage: mesh load create <target> <tps> [--delay MS] [--resp BYTES] [--req BYTES] [--path P] [--no-wait]'
          local target="${1:?$usage}" tps="${2:?$usage}"
          local delay="" resp="" req="" url_path="" wait=1   # not "path": zsh ties that to $PATH
          shift 2
          while [ $# -gt 0 ]; do
            case "$1" in
              --delay) delay="$2"; shift 2 ;;
              --resp) resp="$2"; shift 2 ;;
              --req) req="$2"; shift 2 ;;
              --path) url_path="$2"; shift 2 ;;
              --no-wait) wait=0; shift ;;
              *) echo "mesh load create: unknown option $1" >&2; return 2 ;;
            esac
          done
          _mesh_request POST "/load/$target" "$(_mesh_json tps "$tps" delayMs "$delay" \
            responseBytes "$resp" requestBytes "$req" path "$url_path")" | _mesh_pretty || return 1
          [ "$wait" = 0 ] && return 0
          _mesh_wait "the first results" _mesh_load_settled "$target" || return 1
          _mesh_request GET "/load/$target" | _mesh_load_table 1
          ;;

        list)   _mesh_request GET /load | _mesh_pretty ;;
        get)    _mesh_request GET "/load/${1:?usage: mesh load get <target>}" | _mesh_load_table 1 ;;
        delete) _mesh_request DELETE "/load/${1:?usage: mesh load delete <target>}" | _mesh_pretty ;;

        watch)
          local target="${1:?usage: mesh load watch <target>}" json since="" header=1 latest
          while :; do
            json=$(_mesh_request GET "/load/$target") || return 1
            printf '%s' "$json" | _mesh_load_table "$header" "$since" || return 1
            latest=$(printf '%s' "$json" | python3 -c 'import json, sys
w = json.load(sys.stdin)["windows"]
print(w[-1]["at"] if w else "")')
            since="${latest:-$since}"
            header=0
            sleep 10
          done
          ;;

        *) echo "$_MESH_USAGE" >&2; return 2 ;;
      esac
      ;;

    *)
      echo "mesh: unknown command '$cmd'" >&2
      echo "$_MESH_USAGE" >&2
      return 2
      ;;
  esac
}
