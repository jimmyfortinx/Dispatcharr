package main

import (
	"bytes"
	"context"
	"io"
	"log"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func capture(t *testing.T) *bytes.Buffer {
	t.Helper()
	buf := new(bytes.Buffer)
	old := log.Writer()
	log.SetOutput(buf)
	t.Cleanup(func() { log.SetOutput(old) })
	return buf
}

func TestSingleRequest(t *testing.T) {
	logs := capture(t)
	payload := bytes.Repeat([]byte{0x47, 0x10, 0x00}, 65536)
	var calls atomic.Int32
	src := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.Header.Get("Range") != "bytes=0-" || r.UserAgent() != "Player" || r.Header.Get("Cookie") != "" {
			t.Error("invalid request headers")
		}
		w.Header().Set("Content-Type", "video/MP2T")
		w.Header().Set("Set-Cookie", "private")
		w.WriteHeader(206)
		w.Write(payload)
	}))
	defer src.Close()
	r := httptest.NewRequest("GET", "/test", nil)
	r.Header.Set("Range", "bytes=0-")
	r.Header.Set("Cookie", "local")
	w := httptest.NewRecorder()
	stream(w, r, grant{URL: src.URL + "/secret", Headers: map[string]string{"User-Agent": "Player"}}, src.Client())
	if w.Code != 206 || w.Header().Get("Set-Cookie") != "" || !bytes.Equal(w.Body.Bytes(), payload) || calls.Load() != 1 {
		t.Fatal("stream changed or retried")
	}
	if !strings.Contains(logs.String(), "end=provider_eof") || strings.Contains(logs.String(), "secret") {
		t.Fatal(logs)
	}
}

func TestDisconnectCancelsStalledRequest(t *testing.T) {
	logs := capture(t)
	sent := make(chan struct{})
	src := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "video/mp2t")
		w.Write([]byte("G"))
		w.(http.Flusher).Flush()
		close(sent)
		<-r.Context().Done()
	}))
	defer src.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	r := httptest.NewRequest("GET", "/", nil).WithContext(ctx)
	go func() { <-sent; cancel() }()
	stream(httptest.NewRecorder(), r, grant{URL: src.URL}, src.Client())
	if !strings.Contains(logs.String(), "end=downstream_closed") {
		t.Fatal(logs)
	}
}

func TestHTTPFailureAndPlaylistStayPrivate(t *testing.T) {
	for _, code := range []int{403, 456, 200} {
		src := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/vnd.apple.mpegurl")
			w.Header().Set("Location", "http://private")
			w.WriteHeader(code)
			io.WriteString(w, "private")
		}))
		w := httptest.NewRecorder()
		stream(w, httptest.NewRequest("GET", "/", nil), grant{URL: src.URL}, src.Client())
		src.Close()
		want := code
		if code == 200 {
			want = 502
		}
		if w.Code != want || w.Body.Len() != 0 || w.Header().Get("Location") != "" {
			t.Fatal(w)
		}
	}
}

func TestRedirectDropsCredentials(t *testing.T) {
	original := httptest.NewRequest("GET", "http://origin/", nil)
	next := httptest.NewRequest("GET", "http://edge/", nil)
	next.Header.Set("Authorization", "secret")
	next.Header.Set("Cookie", "secret")
	next.Header.Set("User-Agent", "Player")
	if err := provider().CheckRedirect(next, []*http.Request{original}); err != nil || len(next.Header) != 1 || next.UserAgent() != "Player" {
		t.Fatal(next.Header)
	}
}

func TestPrivateTargetsDenied(t *testing.T) {
	for _, addr := range []string{"127.0.0.1:80", "[::1]:80", "100.80.0.30:80", "10.0.0.1:80", "169.254.169.254:80"} {
		if _, err := publicDial(context.Background(), "tcp", addr); err == nil {
			t.Fatal(addr)
		}
	}
}

func TestBurstMeter(t *testing.T) {
	m := meter{}
	m.read(time.Millisecond, 100)
	m.read(0, 200)
	m.read(6*time.Second, 20)
	if m.peak != 300 || m.total != 320 || m.gaps != 1 || m.longest != 6*time.Second || m.burst != 20 {
		t.Fatal(m)
	}
}

func TestProbe(t *testing.T) {
	for _, tc := range []struct {
		name      string
		head, get int
		body      string
		want      int
	}{
		{"head", 200, 0, "", 200},
		{"get", 405, 206, "G", 206},
		{"rejected", 403, 462, "private", 462},
		{"empty", 405, 200, "", 0},
		{"playlist", 405, 200, "#EXTM3U", 415},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var count atomic.Int32
			src := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				count.Add(1)
				if r.Header.Get("Cookie") != "" || r.UserAgent() != "Player" || r.Header.Get("Accept") != "video/mp2t" {
					t.Error("unexpected probe headers")
				}
				w.Header().Set("Content-Type", "video/mp2t")
				if r.Method == "HEAD" {
					w.WriteHeader(tc.head)
					return
				}
				if tc.get == 0 {
					t.Error("unexpected GET")
					return
				}
				w.WriteHeader(tc.get)
				io.WriteString(w, tc.body)
			}))
			defer src.Close()
			g := grant{URL: src.URL, Headers: map[string]string{"User-Agent": "Player", "Cookie": "private", "Accept": "video/mp2t"}}
			if got := probe(g, src.Client()); got != tc.want {
				t.Fatalf("status %d, want %d", got, tc.want)
			}
			if (tc.get == 0 && count.Load() != 1) || (tc.get != 0 && count.Load() != 2) {
				t.Fatal("unexpected request count", count.Load())
			}
		})
	}
}

func TestProbeBlocksLocalDestination(t *testing.T) {
	src := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Error("local service was contacted")
	}))
	defer src.Close()
	if got := probe(grant{URL: src.URL}, provider()); got != 0 {
		t.Fatal(got)
	}
}
