// Command demo is the sample service for the Envoy service mesh: one small
// program that can become any service, configured entirely by environment.
//
//	GET  /health            liveness, for the ECS health check
//	GET  /                  answers as this service
//	GET  /forward/b/c/...   forwards along a chain: calls b with /forward/c/...,
//	                        and the last service in the chain answers /
//	GET  /stats             this task's calls to each service it has called,
//	                        with SELF_MEASURE=1 only (stats.go)
//
// Any request takes ?delay=<ms> and ?size=<bytes>. They are passed along the
// chain unchanged and applied by whichever service answers, so a load test
// sets the leaf's latency and response size, and every hop before it adds
// only what forwarding costs. POST works the same as GET.
//
// It reads its environment, falling back to the defaults in parentheses:
//
//	SERVICE_NAME          the name it answers as ("unknown")
//	APP_PORT              the port it listens on (8080)
//	MESH_DOMAIN           the suffix that makes a service's name its address (demo.mesh)
//	DEFAULT_TARGET_PORT   the port it calls other services on (8080)
//	SELF_MEASURE=1        count its own calls (stats.go); off by default
//
// The program has no idea a mesh exists. It calls b.demo.mesh like any
// hostname; iptables in the task sends the connection to the local Envoy
// sidecar, and Envoy routes it to one of b's tasks and counts the call. Run
// without a sidecar, behind a load balancer, the same call goes to that
// balancer instead, and nothing counts it for the service. stats.go is the
// counting such a service has to do for itself. It runs only with
// SELF_MEASURE=1, which only the load-balanced services set.
//
// Every answer carries the answering task's zone in X-Zone, and a caller that
// counts its own calls compares it with its own zone. The dashboard's zone
// figure for a mesh service comes only from Envoy's zone-routing counters,
// and for a load-balanced service only from that app count: two methods,
// not one.
package main

import (
	"cmp"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
	"time"
)

var (
	service    = cmp.Or(os.Getenv("SERVICE_NAME"), "unknown")
	meshDomain = cmp.Or(os.Getenv("MESH_DOMAIN"), "demo.mesh")
	targetPort = cmp.Or(os.Getenv("DEFAULT_TARGET_PORT"), "8080")
	zone       = taskZone()
)

// The zone this task runs in, from the ECS task metadata endpoint. Empty off
// ECS, which leaves out the X-Zone header and the zone counts.
func taskZone() string {
	base := os.Getenv("ECS_CONTAINER_METADATA_URI_V4")
	if base == "" {
		return ""
	}
	resp, err := (&http.Client{Timeout: 2 * time.Second}).Get(base + "/task")
	if err != nil {
		return ""
	}
	defer resp.Body.Close()
	var meta struct{ AvailabilityZone string }
	if json.NewDecoder(resp.Body).Decode(&meta) != nil {
		return ""
	}
	return meta.AvailabilityZone
}

const maxDelay = 10 * time.Second

// Every response body is one of these; empty fields are left out.
type body struct {
	Service  string          `json:"service,omitempty"`
	Status   string          `json:"status,omitempty"`
	Message  string          `json:"message,omitempty"`
	Called   string          `json:"called,omitempty"`
	Response json.RawMessage `json:"response,omitempty"`
	Error    string          `json:"error,omitempty"`
	Padding  string          `json:"padding,omitempty"`
}

// One client for every downstream call, keeping connections open between
// calls. Go keeps only two idle connections per host by default, which under
// load would mean opening and closing connections constantly.
var client = &http.Client{
	Timeout:   10 * time.Second,
	Transport: &http.Transport{MaxIdleConnsPerHost: 1024, IdleConnTimeout: 90 * time.Second},
}

func main() {
	http.HandleFunc("/health", func(w http.ResponseWriter, r *http.Request) {
		reply(w, http.StatusOK, body{Service: service, Status: "healthy"})
	})
	http.HandleFunc("/{$}", answer)
	http.HandleFunc("/stats", serveStats)
	http.HandleFunc("/forward/{target}", forward)
	http.HandleFunc("/forward/{target}/{rest...}", forward)
	http.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		reply(w, http.StatusNotFound, body{Error: "not found"})
	})

	port := cmp.Or(os.Getenv("APP_PORT"), "8080")
	fmt.Printf("%s listening on port %s\n", service, port)
	log.Fatal(http.ListenAndServe(":"+port, nil))
}

func answer(w http.ResponseWriter, r *http.Request) {
	q := r.URL.Query()
	delayMs, errDelay := strconv.ParseFloat(strings.TrimSuffix(cmp.Or(q.Get("delay"), "0"), "ms"), 64)
	size, errSize := strconv.Atoi(cmp.Or(q.Get("size"), "0"))
	if errDelay != nil || errSize != nil {
		reply(w, http.StatusBadRequest, body{Error: "delay is milliseconds (e.g. 50 or 50ms), size is bytes"})
		return
	}
	time.Sleep(min(time.Duration(delayMs*float64(time.Millisecond)), maxDelay))

	b := body{Service: service, Message: "Hello from " + service + "!"}
	if size > 0 {
		base, _ := json.Marshal(b)
		b.Padding = strings.Repeat(".", max(0, size-len(base)-len(`,"padding":""`)))
	}
	reply(w, http.StatusOK, b)
}

// /forward/b/c/d asks b for /forward/c/d; the last service in the chain is
// asked for /.
func forward(w http.ResponseWriter, r *http.Request) {
	target, path := r.PathValue("target"), "/"
	if rest := r.PathValue("rest"); rest != "" {
		path = "/forward/" + rest
	}
	// A mesh service's address is just its name plus the mesh domain.
	downstream := url.URL{Scheme: "http", Host: target + "." + meshDomain + ":" + targetPort, Path: path, RawQuery: r.URL.RawQuery}

	start := time.Now()
	resp, err := client.Get(downstream.String())
	if err != nil {
		record(target, time.Since(start), true, "")
		reply(w, http.StatusBadGateway, body{Service: service, Error: fmt.Sprintf("calling %s: %v", target, err)})
		return
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(resp.Body)
	failed := err != nil || resp.StatusCode >= 400
	record(target, time.Since(start), failed, resp.Header.Get("X-Zone"))
	if failed {
		reply(w, http.StatusBadGateway, body{Service: service,
			Error: fmt.Sprintf("%s returned %d", target, resp.StatusCode)})
		return
	}
	// The downstream's JSON is embedded as-is, not parsed and rebuilt.
	reply(w, http.StatusOK, body{Service: service, Called: target, Response: raw})
}

func reply(w http.ResponseWriter, code int, b body) {
	data, err := json.Marshal(b)
	if err != nil {
		code, data = http.StatusBadGateway, []byte(`{"error":"downstream returned invalid JSON"}`)
	}
	// A caller that counts its own calls compares this with its own zone, to
	// tell how often the load balancer in the path kept the call in one zone.
	if zone != "" {
		w.Header().Set("X-Zone", zone)
	}
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Content-Length", strconv.Itoa(len(data)))
	w.WriteHeader(code)
	w.Write(data)
}
