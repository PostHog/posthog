package core

import (
	"bytes"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
)

var completeMMDB = []byte("search tree and data section" + mmdbMetadataMarker + "metadata")

func TestGeoIPExistsNeedsACompleteDatabase(t *testing.T) {
	cases := []struct {
		name    string
		content []byte
		dir     bool
		want    bool
	}{
		{name: "missing", want: false},
		{name: "empty file", content: []byte{}, want: false},
		{name: "file cut off before the metadata", content: completeMMDB[:20], want: false},
		{name: "directory", dir: true, want: false},
		{name: "complete file", content: completeMMDB, want: true},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Chdir(t.TempDir())
			if err := os.MkdirAll(shareDir, 0755); err != nil {
				t.Fatal(err)
			}
			if tc.dir {
				if err := os.Mkdir(mmdbFile, 0755); err != nil {
					t.Fatal(err)
				}
			}
			if tc.content != nil {
				if err := os.WriteFile(mmdbFile, tc.content, 0644); err != nil {
					t.Fatal(err)
				}
			}

			if got := GeoIPExists(); got != tc.want {
				t.Errorf("GeoIPExists() = %v, want %v", got, tc.want)
			}
		})
	}
}

func TestDownloadGeoIPReplacesAnEmptyFile(t *testing.T) {
	serveCompressed(t, completeMMDB)
	writeShareFile(t, mmdbFile, nil)

	if err := DownloadGeoIP(); err != nil {
		t.Fatalf("DownloadGeoIP() error = %v", err)
	}
	got, err := os.ReadFile(mmdbFile)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(got, completeMMDB) {
		t.Errorf("GeoIP database = %q, want %q", got, completeMMDB)
	}
	if _, err := os.Stat(mmdbTmpFile); !os.IsNotExist(err) {
		t.Errorf("temporary file still exists: %v", err)
	}
}

func TestDownloadGeoIPLeavesNoFileWhenTheDownloadIsCutOff(t *testing.T) {
	serveCompressed(t, completeMMDB[:20])

	if err := DownloadGeoIP(); err == nil {
		t.Fatal("DownloadGeoIP() error = nil, want an error")
	}
	for _, path := range []string{mmdbFile, mmdbTmpFile, jsonFile} {
		if _, err := os.Stat(path); !os.IsNotExist(err) {
			t.Errorf("%s exists after a failed download: %v", path, err)
		}
	}
}

// serveCompressed puts a fake curl on PATH that prints body compressed with the real brotli, so
// the download runs without network access. It changes into a new temporary directory.
func serveCompressed(t *testing.T, body []byte) {
	t.Helper()
	brotli, err := exec.LookPath("brotli")
	if err != nil {
		t.Skip("brotli is not installed")
	}
	cmd := exec.Command(brotli, "-c")
	cmd.Stdin = bytes.NewReader(body)
	compressed, err := cmd.Output()
	if err != nil {
		t.Fatal(err)
	}

	bin := t.TempDir()
	if err := os.WriteFile(filepath.Join(bin, "body.br"), compressed, 0644); err != nil {
		t.Fatal(err)
	}
	fakeCurl := "#!/bin/sh\ncat '" + filepath.Join(bin, "body.br") + "'\n"
	if err := os.WriteFile(filepath.Join(bin, "curl"), []byte(fakeCurl), 0755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", bin+string(os.PathListSeparator)+os.Getenv("PATH"))
	t.Chdir(t.TempDir())
}

func writeShareFile(t *testing.T, path string, content []byte) {
	t.Helper()
	if err := os.MkdirAll(shareDir, 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, content, 0644); err != nil {
		t.Fatal(err)
	}
}
