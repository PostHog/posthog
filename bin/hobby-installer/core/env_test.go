package core

import (
	"crypto/rsa"
	"crypto/x509"
	"encoding/pem"
	"errors"
	"os"
	"strings"
	"testing"
)

func TestDedicatedSecretsAreGeneratedAndKept(t *testing.T) {
	for _, key := range []string{
		"INTERNAL_REQUEST_TOKEN",
		"BROWSERLESS_SECRET",
		"RECORDING_API_JWT_SECRET",
		"OBJECT_STORAGE_ACCESS_KEY_ID",
		"OBJECT_STORAGE_SECRET_ACCESS_KEY",
		"OBJECT_STORAGE_REPLAY_ACCESS_KEY_ID",
		"OBJECT_STORAGE_REPLAY_SECRET_ACCESS_KEY",
		"OBJECT_STORAGE_CYMBAL_ACCESS_KEY_ID",
		"OBJECT_STORAGE_CYMBAL_SECRET_ACCESS_KEY",
		"CDP_SEALED_STATE_KEYS",
	} {
		cases := []struct {
			name      string
			existing  string
			wantValue string
		}{
			{name: "fresh install generates it"},
			{name: "upgrade adds it when missing", existing: "POSTHOG_SECRET=s3cret\nDOMAIN=example.com\n"},
			{
				name:      "upgrade keeps an existing value",
				existing:  "POSTHOG_SECRET=s3cret\nDOMAIN=example.com\n" + key + "=keep-me\n",
				wantValue: "keep-me",
			},
		}

		for _, tc := range cases {
			t.Run(key+"/"+tc.name, func(t *testing.T) {
				t.Chdir(t.TempDir())

				if tc.existing == "" {
					config, err := NewEnvConfig("example.com", "latest")
					if err != nil {
						t.Fatal(err)
					}
					if err := config.WriteEnvFile(); err != nil {
						t.Fatal(err)
					}
				} else {
					if err := os.WriteFile(".env", []byte(tc.existing), 0600); err != nil {
						t.Fatal(err)
					}
					if err := UpdateEnvForUpgrade(""); err != nil {
						t.Fatal(err)
					}
				}

				value := ReadEnvValue(key)
				if tc.wantValue != "" && value != tc.wantValue {
					t.Fatalf("%s = %q, want %q", key, value, tc.wantValue)
				}
				if value == "" || value == ReadEnvValue("POSTHOG_SECRET") {
					t.Fatalf("%s = %q, want a value of its own", key, value)
				}
				// The node service builds a Fernet key from it, which takes exactly 32 characters.
				if key == "CDP_SEALED_STATE_KEYS" && tc.wantValue == "" && len(value) != 32 {
					t.Fatalf("%s = %q, want 32 characters", key, value)
				}
			})
		}
	}
}

func TestUpgradeRestrictsEnvToOwner(t *testing.T) {
	t.Chdir(t.TempDir())
	if err := os.WriteFile(".env", []byte("POSTHOG_SECRET=s3cret\nDOMAIN=example.com\n"), 0644); err != nil {
		t.Fatal(err)
	}
	// os.WriteFile applies the umask, so set the mode of an older install explicitly.
	if err := os.Chmod(".env", 0644); err != nil {
		t.Fatal(err)
	}

	if err := UpdateEnvForUpgrade(""); err != nil {
		t.Fatal(err)
	}

	info, err := os.Stat(".env")
	if err != nil {
		t.Fatal(err)
	}
	if mode := info.Mode().Perm(); mode != 0600 {
		t.Fatalf(".env mode = %o, want 600", mode)
	}
}

func TestUpgradeReplacesSharedObjectStorageKeys(t *testing.T) {
	t.Chdir(t.TempDir())
	existing := "POSTHOG_SECRET=s3cret\nDOMAIN=example.com\n" +
		"OBJECT_STORAGE_ACCESS_KEY_ID=object_storage_root_user\n" +
		"OBJECT_STORAGE_SECRET_ACCESS_KEY=\"object_storage_root_password\"\n"
	if err := os.WriteFile(".env", []byte(existing), 0600); err != nil {
		t.Fatal(err)
	}

	if err := UpdateEnvForUpgrade(""); err != nil {
		t.Fatal(err)
	}

	data, err := os.ReadFile(".env")
	if err != nil {
		t.Fatal(err)
	}
	for key, shared := range map[string]string{
		"OBJECT_STORAGE_ACCESS_KEY_ID":     "object_storage_root_user",
		"OBJECT_STORAGE_SECRET_ACCESS_KEY": "object_storage_root_password",
	} {
		if value := ReadEnvValue(key); value == "" || value == shared {
			t.Errorf("%s = %q, want a generated value", key, value)
		}
		if n := strings.Count(string(data), key+"="); n != 1 {
			t.Errorf(".env has %d %s lines, want 1:\n%s", n, key, data)
		}
	}
}

func TestUpdateEnvForUpgradeCaddyKeys(t *testing.T) {
	tests := []struct {
		name    string
		env     string
		want    []string
		notWant []string
	}{
		{
			name: "backfills caddy keys from domain and tls block",
			env:  "DOMAIN=posthog.example.com\nTLS_BLOCK=\"acme_ca https://acme.example.com/directory\"\n",
			want: []string{
				`CADDY_HOST="posthog.example.com, http://, https://"`,
				`CADDY_TLS_BLOCK="acme_ca https://acme.example.com/directory"`,
			},
		},
		{
			name:    "keeps existing caddy host",
			env:     "DOMAIN=posthog.example.com\nCADDY_HOST=\"custom.example.com\"\n",
			want:    []string{`CADDY_HOST="custom.example.com"`},
			notWant: []string{"posthog.example.com, http://"},
		},
		{
			name: "replaces blank caddy keys",
			env:  "DOMAIN=posthog.example.com\nTLS_BLOCK=internal\nCADDY_HOST=\nCADDY_TLS_BLOCK=\"\"\n",
			want: []string{
				`CADDY_HOST="posthog.example.com, http://, https://"`,
				`CADDY_TLS_BLOCK="internal"`,
			},
			notWant: []string{"CADDY_HOST=\n", "CADDY_TLS_BLOCK=\"\"\n"},
		},
		{
			name: "replaces quoted empty caddy host without trailing newline",
			env:  "DOMAIN=posthog.example.com\nCADDY_HOST=''",
			want: []string{`CADDY_HOST="posthog.example.com, http://, https://"`},
		},
		{
			name: "replaces the effective blank duplicate",
			env:  "DOMAIN=posthog.example.com\nCADDY_HOST=custom.example.com\nCADDY_HOST=\n",
			want: []string{`CADDY_HOST="posthog.example.com, http://, https://"`},
		},
		{
			name: "keeps the effective custom duplicate",
			env:  "DOMAIN=posthog.example.com\nCADDY_HOST=\nCADDY_HOST=custom.example.com\n",
			want: []string{`CADDY_HOST=custom.example.com`},
		},
		{
			name:    "skips caddy keys without domain or tls block",
			env:     "TLS_BLOCK=\n",
			notWant: []string{"CADDY_HOST=", "CADDY_TLS_BLOCK="},
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			t.Chdir(t.TempDir())
			if err := os.WriteFile(".env", []byte(tt.env), 0600); err != nil {
				t.Fatal(err)
			}

			if err := UpdateEnvForUpgrade(""); err != nil {
				t.Fatal(err)
			}
			firstData, err := os.ReadFile(".env")
			if err != nil {
				t.Fatal(err)
			}
			if err := UpdateEnvForUpgrade(""); err != nil {
				t.Fatal(err)
			}

			data, err := os.ReadFile(".env")
			if err != nil {
				t.Fatal(err)
			}
			got := string(data)
			if got != string(firstData) {
				t.Errorf("expected second upgrade to keep .env unchanged, got:\n%s", got)
			}
			for _, w := range tt.want {
				if !strings.Contains(got, w+"\n") {
					t.Errorf("expected .env to contain %q, got:\n%s", w, got)
				}
				parts := strings.SplitN(w, "=", 2)
				if actual := ReadEnvValue(parts[0]); actual != strings.Trim(parts[1], "\"'") {
					t.Errorf("expected effective %s value %q, got %q", parts[0], parts[1], actual)
				}
			}
			for _, nw := range tt.notWant {
				if strings.Contains(got, nw) {
					t.Errorf("expected .env not to contain %q, got:\n%s", nw, got)
				}
			}
		})
	}
}

func TestBatchExportsStayOnUnlessTheInstallHasNone(t *testing.T) {
	cases := []struct {
		name  string
		count string
		err   error
		want  bool
	}{
		{"no batch exports", "0\n", nil, false},
		{"some batch exports", "3\n", nil, true},
		{"database not reachable", "", errors.New("exit status 1"), true},
		{"unreadable output", "", nil, true},
	}
	for _, c := range cases {
		if got := keepBatchExportsEnabled(c.count, c.err); got != c.want {
			t.Errorf("%s: keepBatchExportsEnabled(%q, %v) = %v, want %v", c.name, c.count, c.err, got, c.want)
		}
	}
}

func TestEnvHasKeyCountsAnEmptyValueAsSet(t *testing.T) {
	cases := []struct {
		name string
		env  string
		want bool
	}{
		{"absent", "DOMAIN=example.com\n", false},
		{"commented out", "#BATCH_EXPORTS_ENABLED=true\n", false},
		{"empty value", "BATCH_EXPORTS_ENABLED=\n", true},
		{"set value", "BATCH_EXPORTS_ENABLED=false\n", true},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			t.Chdir(t.TempDir())
			if err := os.WriteFile(".env", []byte(c.env), 0600); err != nil {
				t.Fatal(err)
			}
			if got := envHasKey("BATCH_EXPORTS_ENABLED"); got != c.want {
				t.Errorf("envHasKey = %v, want %v", got, c.want)
			}
		})
	}
}

func TestOIDCSigningKeyIsGeneratedAndKept(t *testing.T) {
	cases := []struct {
		name     string
		existing string
		want     string
	}{
		{name: "fresh install generates it"},
		{name: "upgrade adds it when missing", existing: "POSTHOG_SECRET=s3cret\nDOMAIN=example.com\n"},
		{name: "upgrade fills an empty line", existing: "POSTHOG_SECRET=s3cret\nDOMAIN=example.com\nOIDC_RSA_PRIVATE_KEY=\n"},
		{
			name:     "upgrade keeps an existing key",
			existing: "POSTHOG_SECRET=s3cret\nDOMAIN=example.com\nOIDC_RSA_PRIVATE_KEY=\"keep-me\"\n",
			want:     "keep-me",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Chdir(t.TempDir())

			if tc.existing == "" {
				config, err := NewEnvConfig("example.com", "latest")
				if err != nil {
					t.Fatal(err)
				}
				if err := config.WriteEnvFile(); err != nil {
					t.Fatal(err)
				}
			} else {
				if err := os.WriteFile(".env", []byte(tc.existing), 0600); err != nil {
					t.Fatal(err)
				}
				if err := UpdateEnvForUpgrade(""); err != nil {
					t.Fatal(err)
				}
			}

			data, err := os.ReadFile(".env")
			if err != nil {
				t.Fatal(err)
			}
			if n := strings.Count(string(data), "OIDC_RSA_PRIVATE_KEY="); n != 1 {
				t.Fatalf(".env has %d OIDC_RSA_PRIVATE_KEY lines, want 1", n)
			}

			value := ReadEnvValue("OIDC_RSA_PRIVATE_KEY")
			if tc.want != "" {
				if value != tc.want {
					t.Fatalf("OIDC_RSA_PRIVATE_KEY = %q, want %q", value, tc.want)
				}
				return
			}

			// Django replaces the literal "\n" separators with newlines before it reads the key.
			block, rest := pem.Decode([]byte(strings.ReplaceAll(value, `\n`, "\n")))
			if block == nil || strings.TrimSpace(string(rest)) != "" {
				t.Fatalf("OIDC_RSA_PRIVATE_KEY = %q, want one PEM block", value)
			}
			key, err := x509.ParsePKCS8PrivateKey(block.Bytes)
			if err != nil {
				t.Fatal(err)
			}
			if rsaKey, ok := key.(*rsa.PrivateKey); !ok || rsaKey.N.BitLen() != 2048 {
				t.Fatalf("OIDC_RSA_PRIVATE_KEY is %T, want a 2048-bit RSA key", key)
			}
		})
	}
}
