// One process per viewer. Only nginx can redeem the private socket. Dispatcharr
// passes credentials on stdin, never in an HTTP URL, log line or command line.
package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/netip"
	"os"
	"strings"
	"time"
)

type grant struct {
	Ticket, Client, URL string
	Headers             map[string]string
}

func publicDial(ctx context.Context, network, address string) (net.Conn, error) {
	host, port, err := net.SplitHostPort(address)
	if err != nil {
		return nil, err
	}
	ips, err := net.DefaultResolver.LookupNetIP(ctx, "ip", host)
	if err != nil {
		return nil, err
	}
	d := net.Dialer{Timeout: 10 * time.Second}
	for _, ip := range ips {
		ip = ip.Unmap()
		if !ip.IsGlobalUnicast() || ip.IsPrivate() || ip.IsLoopback() || netip.MustParsePrefix("100.64.0.0/10").Contains(ip) {
			continue
		}
		conn, err := d.DialContext(ctx, network, net.JoinHostPort(ip.String(), port))
		if err == nil {
			return conn, nil
		}
	}
	return nil, fmt.Errorf("no reachable public address")
}

func provider() *http.Client {
	return &http.Client{
		Transport: &http.Transport{
			DialContext:           publicDial,
			DisableCompression:    true,
			DisableKeepAlives:     true,
			TLSHandshakeTimeout:   10 * time.Second,
			ResponseHeaderTimeout: 60 * time.Second,
		},
		CheckRedirect: func(req *http.Request, via []*http.Request) error {
			if len(via) > 8 {
				return fmt.Errorf("redirect limit")
			}
			// Only carry player headers beyond the original origin.
			for _, prev := range via {
				if prev.URL.Host != req.URL.Host || prev.URL.Scheme != req.URL.Scheme {
					for key := range req.Header {
						if key != "User-Agent" && key != "Range" && key != "Accept" {
							req.Header.Del(key)
						}
					}
					break
				}
			}
			req.Header.Del("Referer")
			return nil
		},
	}
}

func supportedMedia(resp *http.Response) bool {
	kind := strings.ToLower(strings.TrimSpace(strings.Split(resp.Header.Get("Content-Type"), ";")[0]))
	return (kind == "" || kind == "video/mp2t" || kind == "application/octet-stream" || kind == "video/mpeg") &&
		!strings.HasSuffix(strings.ToLower(resp.Request.URL.Path), ".m3u8")
}

// Probe only on a player request. Follow redirects with the same dialer and
// destination restrictions as playback. Never return a URL or provider body.
func probe(g grant, client *http.Client) int {
	client.Timeout = 5 * time.Second
	for _, method := range []string{http.MethodHead, http.MethodGet} {
		req, err := http.NewRequest(method, g.URL, nil)
		if err != nil {
			return 0
		}
		req.Header.Set("User-Agent", g.Headers["User-Agent"])
		req.Header.Set("Accept", g.Headers["Accept"])
		resp, err := client.Do(req)
		if err != nil {
			continue
		}
		if method == http.MethodHead {
			resp.Body.Close()
			if (resp.StatusCode == 200 || resp.StatusCode == 206) && supportedMedia(resp) {
				return resp.StatusCode
			}
			continue
		}
		defer resp.Body.Close()
		if resp.StatusCode != 200 && resp.StatusCode != 206 {
			return resp.StatusCode
		}
		if !supportedMedia(resp) {
			return http.StatusUnsupportedMediaType
		}
		var first [1]byte
		if _, err := io.ReadFull(resp.Body, first[:]); err != nil {
			return 0
		}
		if first[0] == '#' {
			return http.StatusUnsupportedMediaType
		}
		return resp.StatusCode
	}
	return 0
}

const gap = time.Second

type meter struct {
	started             time.Time
	total, burst, peak  int64
	gaps                int
	longest, downstream time.Duration
}

func (m *meter) read(wait time.Duration, n int) {
	if wait > m.longest {
		m.longest = wait
	}
	if wait >= gap {
		m.gaps++
		log.Printf("provider_wait=%.3fs previous_burst=%d resumed=%t", wait.Seconds(), m.burst, n > 0)
		m.burst = 0
	}
	m.burst += int64(n)
	if m.burst > m.peak {
		m.peak = m.burst
	}
	m.total += int64(n)
}

func (m *meter) summary(reason string) {
	sec := time.Since(m.started).Seconds()
	log.Printf("end=%s duration=%.3fs bytes=%d avg_mbps=%.3f gaps=%d max_read_wait=%.3fs peak_burst=%d write_wait=%.3fs",
		reason, sec, m.total, float64(m.total)*8/1e6/sec, m.gaps, m.longest.Seconds(), m.peak, m.downstream.Seconds())
}

func stream(w http.ResponseWriter, r *http.Request, g grant, client *http.Client) {
	m := meter{started: time.Now()}
	reason := "provider_open_error"
	defer func() { m.summary(reason) }()
	req, err := http.NewRequestWithContext(r.Context(), "GET", g.URL, nil)
	if err != nil {
		w.WriteHeader(502)
		return
	}
	for k, v := range g.Headers {
		req.Header.Set(k, v)
	}
	if v := r.Header.Get("Range"); v != "" {
		req.Header.Set("Range", v)
	}
	resp, err := client.Do(req)
	if err != nil {
		if r.Context().Err() != nil {
			reason = "downstream_closed"
		} else {
			w.WriteHeader(502)
		}
		return
	}
	defer resp.Body.Close()
	log.Printf("status=%d headers=%.3fs", resp.StatusCode, time.Since(m.started).Seconds())
	w.Header().Set("Cache-Control", "private, no-store")
	if resp.StatusCode != 200 && resp.StatusCode != 206 {
		reason = "provider_http"
		// Never forward an external Location, a login page or provider cookies.
		if resp.StatusCode >= 400 {
			if value := resp.Header.Get("Content-Range"); value != "" {
				w.Header().Set("Content-Range", value)
			}
			w.WriteHeader(resp.StatusCode)
		} else {
			w.WriteHeader(502)
		}
		return
	}
	if !supportedMedia(resp) {
		reason = "unsupported_media"
		w.WriteHeader(502)
		return
	}
	for _, k := range []string{"Content-Length", "Content-Range", "Accept-Ranges"} {
		if v := resp.Header.Get(k); v != "" {
			w.Header().Set(k, v)
		}
	}
	w.Header().Set("Content-Type", "video/mp2t")
	nextReport := time.Now().Add(5 * time.Second)
	out := http.NewResponseController(w)
	buf := make([]byte, 32*1024)
	// Record a wait past Relay's usual threshold without aborting the read.
	alarm := time.AfterFunc(5*time.Second, func() { log.Print("provider_wait_pending=5s") })
	defer alarm.Stop()
	for {
		before := time.Now()
		alarm.Reset(5 * time.Second)
		n, readErr := resp.Body.Read(buf)
		alarm.Stop()
		wait := time.Since(before)
		if r.Context().Err() != nil {
			log.Printf("pending_read=%.3fs", wait.Seconds())
			reason = "downstream_closed"
			return
		}
		if n > 0 && m.total == 0 {
			// Reject an HLS playlist mislabelled as binary. Never hand the player its URLs.
			if buf[0] == '#' {
				reason = "unsupported_media"
				w.Header().Del("Content-Length")
				w.WriteHeader(502)
				return
			}
			w.WriteHeader(resp.StatusCode)
			log.Printf("first_byte=%.3fs", time.Since(m.started).Seconds())
		}
		m.read(wait, n)
		if n > 0 {
			start := time.Now()
			_, err = w.Write(buf[:n])
			if err == nil {
				err = out.Flush()
			}
			m.downstream += time.Since(start)
			if err != nil {
				reason = "downstream_write_error"
				return
			}
			// A short stream can end before the first periodic report.
			// Dispatcharr only reuses links after a successful downstream write.
			if m.total == int64(n) || time.Now().After(nextReport) {
				fmt.Fprintf(os.Stderr, "bytes=%d\n", m.total)
				nextReport = time.Now().Add(5 * time.Second)
			}
		}
		if readErr != nil {
			if readErr == io.EOF {
				reason = "provider_eof"
				return
			}
			reason = "provider_read_error"
			// A truncated body must not look like a clean EOF to nginx.
			panic(http.ErrAbortHandler)
		}
	}
}

func main() {
	var g grant
	if json.NewDecoder(os.Stdin).Decode(&g) != nil {
		os.Exit(1)
	}
	if len(os.Args) == 2 && os.Args[1] == "probe" {
		fmt.Println(probe(g, provider()))
		return
	}
	if len(g.Ticket) != 32 {
		os.Exit(1)
	}
	log.SetPrefix("VPNRedirect [" + g.Client + "] ")
	log.SetFlags(0)
	listener, err := net.Listen("unix", "/tmp/vpn-"+g.Ticket+".sock")
	if err != nil {
		os.Exit(1)
	}
	defer listener.Close()
	// The process and nginx workers run under the same uid.
	if os.Chmod(listener.Addr().String(), 0600) != nil {
		return
	}
	done := make(chan struct{}, 1)
	go func() { io.Copy(io.Discard, os.Stdin); done <- struct{}{} }()
	claim := time.AfterFunc(15*time.Second, func() { done <- struct{}{} })
	server := http.Server{
		ReadHeaderTimeout: 10 * time.Second,
		Handler:           http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { stream(w, r, g, provider()) }),
		ConnState: func(_ net.Conn, state http.ConnState) {
			// Only nginx's first connection may claim this socket.
			if state == http.StateNew {
				claim.Stop()
				listener.Close()
			}
			if state == http.StateClosed {
				done <- struct{}{}
			}
		},
	}
	server.SetKeepAlivesEnabled(false)
	fmt.Println("ready")
	go server.Serve(listener)
	<-done
}
