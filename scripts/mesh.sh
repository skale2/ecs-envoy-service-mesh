# shellcheck shell=bash
# Command-line client for the mesh's service API. Works in bash and zsh.
#
#   source scripts/mesh.sh
#   mesh help
#
# Needs the AWS CLI, awscurl, python3 and credentials for the mesh's account.
# The API endpoint is read from the mesh stack's outputs on first use and
# exported as MESH_API, so later commands skip the lookup; set it yourself to
# skip it entirely, or set MESH_STACK if the stack has another name. Every
# command exports AWS_REGION=us-west-2 (or MESH_REGION, if set).
#
# MESH_PROFILE names the AWS profile every mesh command uses, without changing
# AWS_PROFILE for the rest of your shell. Point it at a profile whose
# credentials refresh themselves (a credential_process or SSO profile) and you
# set it up once, e.g. `export MESH_PROFILE=mesh-demo` in your shell's rc file.
#
# Commands print tables and one-line summaries. MESH_JSON=1 prints the API's
# own JSON instead, for scripts.

_MESH_USAGE='mesh create <name> [demo|perf|<image-uri>] [--count N] [--tasks N] [--port N] [--nlb|--alb] [--calls a,b] [--no-wait]
mesh scale  <name> <tasks> [--no-wait]
mesh list
mesh get    <name>
mesh delete <name>
mesh stats  <name>
mesh exec   <name> <command...>

mesh load create <target> <tps> [--delay MS] [--resp BYTES] [--req BYTES] [--path P] [--no-wait]
mesh load list
mesh load get    <target>
mesh load watch  <target>
mesh load delete <target>

  demo     the sample app (default)
  perf     Fortio, which honours the --delay and --resp a load test asks for
  --count  replicas behind the one name, 1 to 10; --tasks for more
  --tasks  up to 200; the fleet adds instances when tasks do not fit
  --nlb    no Envoy sidecar: the service gets an NLB of its own, to compare against
  --alb    the same, with an ALB, which balances per request as the mesh does
  --calls  the services it calls, so its sidecars get config for those alone; "*" is
           every one, as when it says nothing. On an existing service it changes only that
  <tps>    up to 1,000,000; split across as many load tasks as it takes
  --path   a route like /forward/b/c loads a chain: target -> b -> c
  stats    requests per replica, summed over every Envoy that calls it'

# Look up the API URL once and export it. This has to run in the caller's own
# shell: inside $(...) or a pipeline the assignment would be made in a
# subshell and vanish, which is why mesh() calls it directly.
_mesh_resolve_api() {
  [ -n "${MESH_API:-}" ] && return 0
  local url
  url=$(_mesh_aws cloudformation describe-stacks \
    --stack-name "${MESH_STACK:-DemoEnvoyServiceMesh}" \
    --query "Stacks[0].Outputs[?contains(OutputKey,'ServiceApiEndpoint')].OutputValue | [0]" \
    --output text) || return 1
  case "$url" in
    https://*) export MESH_API="$url" ;;
    *) echo "mesh: no API endpoint output on stack ${MESH_STACK:-DemoEnvoyServiceMesh}" >&2; return 1 ;;
  esac
}

# aws and awscurl, with MESH_PROFILE's credentials when it is set.
_mesh_aws() {
  if [ -n "${MESH_PROFILE:-}" ]; then aws --profile "$MESH_PROFILE" "$@"; else aws "$@"; fi
}
# awscurl reads a profile's keys only from the credentials file. For anything
# else (credential_process, SSO) it falls back to botocore's default chain,
# which ignores --profile but honours AWS_PROFILE, and puts exported keys
# first. So the profile goes in through the environment of this one command,
# with any exported keys removed from it; the caller's shell is not changed.
_mesh_awscurl() {
  if [ -n "${MESH_PROFILE:-}" ]; then
    env -u AWS_ACCESS_KEY_ID -u AWS_SECRET_ACCESS_KEY -u AWS_SESSION_TOKEN -u AWS_SECURITY_TOKEN \
      AWS_PROFILE="$MESH_PROFILE" awscurl --profile "$MESH_PROFILE" "$@"
  else
    awscurl "$@"
  fi
}

# _mesh_request <method> <path> [json-body]
_mesh_request() {
  local api="${MESH_API%/}"
  if [ -n "${3:-}" ]; then
    _mesh_awscurl --service execute-api --region "$AWS_REGION" -X "$1" -d "$3" "$api$2"
  else
    _mesh_awscurl --service execute-api --region "$AWS_REGION" -X "$1" "$api$2"
  fi
}

# A JSON object from key/value pairs, leaving out empty values.
_mesh_json() {
  python3 -c 'import json, sys
a = sys.argv[1:]
print(json.dumps({k: v for k, v in zip(a[::2], a[1::2]) if v != ""}))' "$@"
}

# The JSON body $1 with dependsOn from --calls $2: a,b is those services, and
# "*" is null, every service.
_mesh_calls() {
  python3 -c 'import json, sys
body, calls = json.loads(sys.argv[1]), sys.argv[2]
body["dependsOn"] = None if calls == "*" else calls.split(",")
print(json.dumps(body))' "$1" "$2"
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

# _mesh_show <what> <name> [args...]: an API response, on stdin, as text.
# An error response is printed to stderr, and fails.
_MESH_SHOW='import json, os, re, sys
what, name, args = sys.argv[1], sys.argv[2], sys.argv[3:]
text = sys.stdin.read()
try:
    d = json.loads(text)
except ValueError:
    sys.exit(text.strip() or "Mesh API error: no response")
error = isinstance(d, dict) and (d.get("error") or d.get("message"))
if os.environ.get("MESH_JSON"):
    print(json.dumps(d, indent=2))
    sys.exit(1 if error else 0)
if error:
    error, quoted = str(error), "\"%s\"" % name
    state = re.match(r"service \S+ is ([A-Z_]+); a load test needs it created or on its way$", error)
    proxy = re.match(r"service \S+ is behind its own ([A-Z]+),", error)
    if what in ("get", "stats") and error.endswith(" is not in the mesh"):
        error = quoted + (" is not in the mesh: deleted, or never created. \"mesh list\" shows what is." if what == "get"
                          else " is not a service in the mesh. Run \"mesh list\".")
    elif what == "load-get" and error.startswith("no load test against"):
        error = "No load test against %s (none was started)." % quoted
    elif proxy:
        error = ("%s sits behind its own %s, so the mesh cannot see its replicas: it routes to the load balancer, "
                 "which spreads requests itself. Run \"mesh get %s\" for its task count." % (quoted, proxy.group(1), name))
    elif state:
        error = "Load test not started: %s is %s. Run \"mesh get %s\" for why." % (name, state.group(1), name)
    else:
        error = "Mesh API error: " + error
    sys.exit(error)
def table(headers, rows, right=()):
    widths = [max(map(len, col)) for col in zip(headers, *rows)]
    return "\n".join("  ".join(c.rjust(w) if i in right else c.ljust(w) for i, (c, w) in enumerate(zip(r, widths))).rstrip()
                     for r in [headers] + rows)
def plural(n, word):
    return "%s %s%s" % (n, word, "" if n == 1 else "s")
if what == "list":
    rows = [[s["name"], "%s:%s" % (s["hostname"], s["port"]), s["status"]] for s in sorted(d["services"], key=lambda s: s["name"])]
    print(table(["NAME", "ENDPOINT", "STATUS"], rows) + "\n\n%d service(s)" % len(rows) if rows else "No services in the mesh.")
elif what == "get":
    t = d.get("tasks") or {}
    print("%s\n  endpoint  %s:%s\n  status    %s" % (d["name"], d["hostname"], d["port"], d["status"]))
    if t.get("desired") is not None:
        print("  replicas  %s%s running" % (t.get("running"), "" if t.get("running") == t["desired"] else " of %s requested" % t["desired"]))
    if d["status"] == "FAILED" and d.get("reason"):
        print("  reason    " + " ".join(str(d["reason"]).split()))
elif what == "create":
    tasks, before, wait = args
    had = (json.loads(before).get("tasks") or {}).get("desired") if before.startswith("{") else None
    replicas = plural(int(tasks or had or 1), "replica")
    if d["status"] == "UNCHANGED":
        print("%s is unchanged (%s)." % (name, replicas))
    elif d["status"] == "UPDATED":
        print("%s now calls %s." % (name, ", ".join(d["dependsOn"]) or "nothing else" if d.get("dependsOn") is not None
                                    else "every service"))
    elif d["status"] == "CREATING":
        print("Creating %s (%s) \u2192 %s" % (name, replicas, d["hostname"]))
        if wait == "0":
            print("This takes about two minutes. Run \"mesh get %s\" until it is READY." % name)
    else:
        print("Updating %s: %s -> %s" % (name, "?" if had is None else had, replicas))
elif what == "delete":
    print("Deleted %s. Its stack had not started, so it is gone now." % name if d.get("status") == "DELETED"
          else "Deleting %s. The name disappears from \"mesh list\" once removal finishes." % name)
elif what == "stats":
    replicas = sorted(d.get("replicas") or [], key=lambda r: r["address"])
    total = sum(int(r.get("requests", 0)) for r in replicas)
    rows = [[r["address"], str(r["requests"]), "%.0f%%" % (100 * r["requests"] / total) if total else "-",
             "healthy" if r.get("healthy") else "unhealthy"] for r in replicas]
    print("%s: %d replica(s), requests summed over every caller\x27s Envoy (edge proxy, load tests, mesh services)\n%s\n\n"
          "%d request(s) in total, counted since each caller\x27s Envoy started." % (name, len(rows), table(["REPLICA", "REQUESTS", "SHARE", "HEALTH"], rows), total)
          if rows else "No replicas of \"%s\" in any Envoy\x27s view yet." % name)
elif what == "load-list":
    num = lambda v, f: f(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else "-"
    count = lambda v: ("{:,.0f}" if float(v).is_integer() else "{:,.1f}").format(v)
    size = lambda v: "%.1fMB" % (v / 1048576) if v >= 1048576 else "%.1fKB" % (v / 1024) if v >= 1024 else "%.0fB" % v
    vcpu = lambda v: ("%.2f" % (v / 1024)).rstrip("0").rstrip(".")
    cols = ["TARGET", "STATUS", "TPS", "GENERATORS", "TPS/GEN", "vCPU/GEN", "DELAY", "REQ", "RESP", "PATH"]
    rows = [[l.get("target") or "-", l.get("status") or "-"] + [num(l.get(k), f) for k, f in (
        ("tps", count), ("tasks", count), ("taskTps", count), ("taskCpu", vcpu), ("delayMs", "{:,.0f}ms".format),
        ("requestBytes", size), ("responseBytes", size))] for l in d["loads"]]
    room = max(12, 120 - sum(max(map(len, col)) + 2 for col in zip(cols[:-1], *rows)))
    for row, l in zip(rows, d["loads"]):
        path = l.get("path") or "-"
        row.append(path if len(path) <= room else path[:room - 1] + "\u2026")
    print(table(cols, rows, right=range(2, 9)) if rows else "No load tests running.")
elif what == "load-create":
    body = {k: int(v) if v.isdigit() else v for k, v in json.loads(args[0]).items()}
    if d["status"] == "REPLACING":
        old, changes = d.get("previous") or {}, []
        for key, label, unit in (("delayMs", "delay", " ms"), ("requestBytes", "req", " B"), ("responseBytes", "resp", " B"), ("path", "path", "")):
            was, now = old.get(key, 0 if unit else "/"), body.get(key, 0 if unit else "/")
            changes += ["%s %s -> %s%s" % (label, was, now, unit)] if was != now else []
        print("Replacing the load test against %s: %s TPS -> %s TPS%s.\nThe new generator\x27s first window is about a minute away; "
              "\"mesh load get %s\" shows it." % (name, old.get("tps", "?"), body["tps"], " (%s)" % ", ".join(changes) if changes else "", name))
    elif d["status"] == "UNCHANGED":
        print("The load test against %s already runs with these settings. \"mesh load get %s\" shows it." % (name, name))
    else:
        print("Starting %s \u2192 %s at %s TPS on %s" % (d["service"], name, body["tps"], plural(d.get("tasks", 1), "load generator")))
        if d.get("targetStatus") == "CREATING":
            print("%s is still being created: its requests fail until the mesh routes it." % name)
        if args[1] == "0":
            print("Run \"mesh load get %s\" in about a minute for the first results." % name)
elif what == "load-get":
    row = "  {:9} {:>9} {:>9} {:>9} {:>9} {:>9} {:>7} {:>6}"
    if args[0] == "1":
        print("{service} \u2192 {target}  {tps} TPS  delay {delayMs}ms  req {requestBytes}B  resp {responseBytes}B  {path}  {status}".format(**d))
        print(row.format("window", "achieved", "p50", "p90", "p99", "p99.9", "errors", "tasks"))
        if not d["windows"]:
            print("  no results yet (the first window lands about 30s after start)")
    for w in d["windows"]:
        if w["at"] > (args[1:] or [""])[0]:
            ms = ["{}ms".format(w[k]) for k in ("p50Ms", "p90Ms", "p99Ms", "p999Ms")]
            print(row.format(w["at"][11:19], w["achievedTps"], *ms, w["errors"], w.get("tasks", 1)))
elif what == "load-delete":
    print("Stopping the load test against %s." % name)'
_mesh_show() { python3 -c "$_MESH_SHOW" "$@"; }

# _mesh_is <regex> <value>: zsh's =~ needs a module that is not always there.
_mesh_is() { printf '%s\n' "$2" | LC_ALL=C grep -Eqx -- "$1"; }

# _mesh_one <usage> <args...>: exactly one argument, a service name as the API takes it.
_mesh_one() {
  [ $# -eq 2 ] || { echo "$1" >&2; return 2; }
  _mesh_is '[a-z][a-z0-9-]{1,30}' "$2" && return 0
  echo "Names are lowercase letters, digits and hyphens, starting with a letter (2-31 characters)." >&2
  return 2
}

# _mesh_int <min> <max> <option> [<value> ...]: a whole number in range.
_mesh_int() {
  [ $# -ge 4 ] || { echo "Option \"$3\" needs a value." >&2; return 2; }
  _mesh_is '[0-9]{1,9}' "$4" && [ "$4" -ge "$1" ] && [ "$4" -le "$2" ] && return 0
  echo "$3 must be a whole number from $1 to $2." >&2
  return 2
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
      local usage='Usage: mesh create <name> [demo|perf|<image-uri>] [--count N] [--tasks N] [--port N] [--nlb|--alb] [--calls a,b] [--no-wait]'
      local name="" image="" tasks="" port="" proxy="" calls="" wait=1 before body out
      while [ $# -gt 0 ]; do
        case "$1" in
          --count) _mesh_int 1 10 "$@" || return 2; tasks="$2"; shift 2 ;;
          --tasks) _mesh_int 1 200 "$@" || return 2; tasks="$2"; shift 2 ;;
          --port) _mesh_int 1 65535 "$@" || return 2; port="$2"; shift 2 ;;
          --nlb) proxy=nlb; shift ;;
          --alb) proxy=alb; shift ;;
          --calls) [ $# -ge 2 ] || { echo "Option \"$1\" needs a value." >&2; return 2; }; calls="$2"; shift 2 ;;
          --no-wait) wait=0; shift ;;
          -*) echo "Unknown option \"$1\"." >&2; return 2 ;;
          *) if [ -z "$name" ]; then name="$1"; elif [ -z "$image" ]; then image="$1"; else echo "$usage" >&2; return 2; fi; shift ;;
        esac
      done
      [ -n "$name" ] || { echo "$usage" >&2; return 2; }
      _mesh_one "$usage" "$name" || return 2
      [ -z "$calls" ] || _mesh_is '\*|[a-z][a-z0-9-]{1,30}(,[a-z][a-z0-9-]{1,30})*' "$calls" ||
        { echo '--calls takes service names, like a,b, or "*" for every service.' >&2; return 2; }
      case "$name" in *-load) echo 'Names ending in "-load" are reserved for load tests.' >&2; return 2 ;; esac
      # Its replicas before, for "Updating <name>: 3 -> 5 replicas".
      before=$(_mesh_request GET "/services/$name" 2>/dev/null)
      body=$(_mesh_json image "$image" tasks "$tasks" port "$port" proxy "$proxy")
      [ -z "$calls" ] || body=$(_mesh_calls "$body" "$calls")
      out=$(_mesh_request POST "/services/$name" "$body")
      printf '%s\n' "$out" | _mesh_show create "$name" "$tasks" "$before" "$wait" || return 1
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

    list)   _mesh_request GET /services | _mesh_show list "" ;;
    get)    _mesh_one "Usage: mesh get <name>" "$@" && _mesh_request GET "/services/$1" | _mesh_show get "$1" ;;
    delete) _mesh_one "Usage: mesh delete <name>" "$@" && _mesh_request DELETE "/services/$1" | _mesh_show delete "$1" ;;

    stats)  _mesh_one "Usage: mesh stats <name>" "$@" && _mesh_request GET "/services/$1/replicas" | _mesh_show stats "$1" ;;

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
          local usage='Usage: mesh load create <target> <tps> [--delay MS] [--resp BYTES] [--req BYTES] [--path P] [--no-wait]'
          local target="" tps="" delay="" resp="" req="" url_path="" wait=1 body   # not "path": zsh ties that to $PATH
          while [ $# -gt 0 ]; do
            case "$1" in
              --delay) _mesh_int 0 10000 "$@" || return 2; delay="$2"; shift 2 ;;
              --resp) _mesh_int 0 262144 "$@" || return 2; resp="$2"; shift 2 ;;
              --req) _mesh_int 0 262144 "$@" || return 2; req="$2"; shift 2 ;;
              --path) [ $# -ge 2 ] || { echo "Option \"$1\" needs a value." >&2; return 2; }; url_path="$2"; shift 2 ;;
              --no-wait) wait=0; shift ;;
              -*) echo "Unknown option \"$1\"." >&2; return 2 ;;
              *) if [ -z "$target" ]; then target="$1"; elif [ -z "$tps" ]; then tps="$1"; else echo "$usage" >&2; return 2; fi; shift ;;
            esac
          done
          [ -n "$tps" ] || { echo "$usage" >&2; return 2; }
          _mesh_one "$usage" "$target" && _mesh_int 1 1000000 "<tps>" "$tps" || return 2
          [ -z "$url_path" ] || _mesh_is '/[A-Za-z0-9/._-]*' "$url_path" || { echo "--path must be a URL path such as /forward/predict." >&2; return 2; }
          body=$(_mesh_json tps "$tps" delayMs "$delay" responseBytes "$resp" requestBytes "$req" path "$url_path")
          _mesh_request POST "/load/$target" "$body" | _mesh_show load-create "$target" "$body" "$wait" || return 1
          [ "$wait" = 0 ] && return 0
          _mesh_wait "the first results" _mesh_load_settled "$target" || return 1
          _mesh_request GET "/load/$target" | _mesh_show load-get "$target" 1
          ;;

        list)   _mesh_request GET /load | _mesh_show load-list "" ;;
        get)    _mesh_one "Usage: mesh load get <target>" "$@" && _mesh_request GET "/load/$1" | _mesh_show load-get "$1" 1 ;;
        delete) _mesh_one "Usage: mesh load delete <target>" "$@" && _mesh_request DELETE "/load/$1" | _mesh_show load-delete "$1" ;;

        watch)
          local target="${1:?usage: mesh load watch <target>}" json since="" header=1 latest
          while :; do
            json=$(_mesh_request GET "/load/$target") || return 1
            printf '%s' "$json" | _mesh_show load-get "$target" "$header" "$since" || return 1
            latest=$(printf '%s' "$json" | python3 -c 'import json, sys
w = json.load(sys.stdin)["windows"]
print(w[-1]["at"] if w else "")')
            since="${latest:-$since}"
            header=0
            sleep 10
          done
          ;;

        "") echo "Usage: mesh load create|list|get|delete|watch ..." >&2; return 2 ;;
        *) echo "Unknown load subcommand \"$sub\". Try: create, list, get, delete, watch." >&2; return 2 ;;
      esac
      ;;

    *)
      echo "Unknown mesh subcommand \"$cmd\". Type \"mesh help\"." >&2
      return 2
      ;;
  esac
}
