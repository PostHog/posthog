package app_test

import (
	"bufio"
	"crypto/tls"
	"fmt"
	"io"
	"net"
	"net/http"
	"testing"
	"time"
)

func TestGitRejectsUnreadHTTP1Bodies(t *testing.T) {
	for _, tc := range []struct {
		name, method, path, extra, payload string
		grantStatus, status                int
	}{
		{"invalid discovery", "GET", "/v1/git/example/repo.git/info/refs?service=git-upload-pack", "", "", 0, 400},
		{"denied upload", "POST", "/v1/git/example/repo.git/git-upload-pack", "", "", 404, 403},
		{"invalid compressed upload", "POST", "/v1/git/example/repo.git/git-upload-pack", "Content-Encoding: gzip\r\n", "not-gzip!!", 0, 400},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newGitFixture(t)
			f.grantStatus.Store(int32(tc.grantStatus))
			client := f.client(t, &f.relayCert)
			connection, err := tls.DialWithDialer(&net.Dialer{Timeout: 10 * time.Second}, "tcp", f.registration.Authority, client.Transport.(*http.Transport).TLSClientConfig)
			if err != nil {
				t.Fatal(err)
			}
			defer connection.Close()
			if err := connection.SetDeadline(time.Now().Add(10 * time.Second)); err != nil {
				t.Fatal(err)
			}
			_, err = fmt.Fprintf(connection, "%s %s HTTP/1.1\r\nHost: %s\r\nAuthorization: Bearer %s\r\nContent-Type: application/x-git-upload-pack-request\r\nContent-Length: 100\r\n%s\r\n%s", tc.method, tc.path, f.registration.Authority, f.capability(t, f.signer, "initial"), tc.extra, tc.payload)
			if err != nil {
				t.Fatal(err)
			}
			response, err := http.ReadResponse(bufio.NewReader(connection), nil)
			if err != nil {
				t.Fatal(err)
			}
			defer response.Body.Close()
			if _, err := io.ReadAll(response.Body); err != nil || response.StatusCode != tc.status || !response.Close {
				t.Fatalf("status=%d close=%v body_error=%v", response.StatusCode, response.Close, err)
			}
			if f.upstreams.Load() != 0 {
				t.Fatal("rejected upload reached upstream")
			}
		})
	}
}
func TestGitRejectionDoesNotDrainUnfinishedHTTP1Body(t *testing.T) {
	for _, tc := range []struct {
		name string
		want int
	}{
		{"missing capability", http.StatusUnauthorized},
		{"invalid capability", http.StatusUnauthorized},
		{"registry unavailable", http.StatusServiceUnavailable},
		{"audit unavailable", http.StatusServiceUnavailable},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newGitFixture(t)
			token := f.capability(t, f.signer, "initial")
			switch tc.name {
			case "missing capability":
				token = ""
			case "invalid capability":
				token = "synthetic-invalid-capability"
			case "registry unavailable":
				f.registryCode.Store(http.StatusServiceUnavailable)
			case "audit unavailable":
				if err := f.audit.Close(t.Context()); err != nil {
					t.Fatal(err)
				}
			}
			client := f.client(t, &f.relayCert)
			config := client.Transport.(*http.Transport).TLSClientConfig.Clone()
			config.ServerName, config.NextProtos = "localhost", []string{"http/1.1"}
			connection, err := tls.DialWithDialer(&net.Dialer{Timeout: 2 * time.Second}, "tcp", f.registration.Authority, config)
			if err != nil {
				t.Fatal(err)
			}
			defer connection.Close()
			if err := connection.SetDeadline(time.Now().Add(2 * time.Second)); err != nil {
				t.Fatal(err)
			}
			_, err = fmt.Fprintf(connection, "POST /v1/git/example/repo.git/git-upload-pack HTTP/1.1\r\nHost: %s\r\nContent-Type: application/x-git-upload-pack-request\r\nContent-Length: 1\r\nAuthorization: Bearer %s\r\n\r\n", f.registration.Authority, token)
			if err != nil {
				t.Fatal(err)
			}
			response, err := http.ReadResponse(bufio.NewReader(connection), nil)
			if err != nil {
				t.Fatalf("rejection waited for an unread body: %v", err)
			}
			defer response.Body.Close()
			if _, err := io.Copy(io.Discard, response.Body); err != nil || response.StatusCode != tc.want || !response.Close {
				t.Fatalf("rejection: status=%d close=%v error=%v", response.StatusCode, response.Close, err)
			}
			if f.grants.Load() != 0 || f.upstreams.Load() != 0 {
				t.Fatal("rejected request reached grant lookup or upstream")
			}
		})
	}
}
