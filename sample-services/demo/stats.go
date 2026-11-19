// What a service has to count for itself when no sidecar counts for it: for
// each service it calls, the requests, the errors, recent latencies, and how
// many answers came back from its own zone. GET /stats serves them.
//
// It runs only with SELF_MEASURE=1, which the ALB- and NLB-fronted service
// definitions set. In the mesh, Envoy counts every call, so a mesh service
// counts nothing and its /stats is a 404.
//
// The zone count compares each answer's X-Zone header with this task's zone,
// so it records where the answer came from. For a mesh service the dashboard
// reads Envoy's zone-routing counters instead, which record where Envoy chose
// to send each request. Both answer "did the call stay in the caller's zone",
// but from different sides, not by the same method.
package main

import (
	"encoding/json"
	"math"
	"net/http"
	"os"
	"slices"
	"sync"
	"time"
)

// Calls to one service: running totals, and the latest latencies, kept in a
// ring so a percentile reflects recent traffic rather than all of it.
type calls struct {
	mu                sync.Mutex
	requests, errors  uint64
	sameZone, offZone uint64
	recentMs          [2048]float64
	n                 int
}

var selfMeasure = os.Getenv("SELF_MEASURE") == "1"

var outbound sync.Map // target name -> *calls

// servedBy is the answering task's zone, empty when it didn't report one.
func record(target string, took time.Duration, failed bool, servedBy string) {
	if !selfMeasure {
		return
	}
	c, _ := outbound.LoadOrStore(target, &calls{})
	stats := c.(*calls)
	stats.mu.Lock()
	defer stats.mu.Unlock()
	stats.requests++
	if failed {
		stats.errors++
	}
	if servedBy != "" && zone != "" {
		if servedBy == zone {
			stats.sameZone++
		} else {
			stats.offZone++
		}
	}
	stats.recentMs[stats.n%len(stats.recentMs)] = float64(took.Microseconds()) / 1000
	stats.n++
}

// The same shape the dashboard reads from Envoy: per target, the totals and
// recent p50 and p99.
func serveStats(w http.ResponseWriter, r *http.Request) {
	if !selfMeasure {
		reply(w, http.StatusNotFound, body{Service: service,
			Error: "this service does not count its own calls; SELF_MEASURE=1 turns it on where no sidecar counts them"})
		return
	}
	out := map[string]any{}
	outbound.Range(func(target, c any) bool {
		stats := c.(*calls)
		stats.mu.Lock()
		recent := slices.Clone(stats.recentMs[:min(stats.n, len(stats.recentMs))])
		requests, errors := stats.requests, stats.errors
		sameZone, offZone := stats.sameZone, stats.offZone
		stats.mu.Unlock()
		slices.Sort(recent)
		at := func(p float64) float64 { return recent[int(p*float64(len(recent)-1))] }
		edge := map[string]any{
			"requests": requests, "errors": errors,
			"p50Ms": at(0.50), "p99Ms": at(0.99),
			"sameZone": sameZone, "offZone": offZone,
		}
		if zoned := sameZone + offZone; zoned > 0 {
			edge["sameZonePct"] = math.Round(float64(sameZone)*1000/float64(zoned)) / 10
		}
		out[target.(string)] = edge
		return true
	})
	data, _ := json.Marshal(out)
	w.Header().Set("Content-Type", "application/json")
	w.Write(data)
}
