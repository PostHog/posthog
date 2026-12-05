package core

import (
	"errors"
	"os"
	"strings"
	"testing"
)

func TestFailedObjectStorageMergeDoesNotFailTheUpgrade(t *testing.T) {
	original := mergeObjectStorage
	t.Cleanup(func() { mergeObjectStorage = original })
	mergeObjectStorage = func() error { return errors.New("exit status 1") }

	for _, step := range GetInstallSteps() {
		if step.Name == "Start PostHog stack" {
			t.Fatal("the merge must run before the stack starts, so no service writes during the copy")
		}
		if step.Name != "Merge object storage" {
			continue
		}
		result := step.Run(InstallConfig{IsUpgrade: true})
		if result.Err != nil {
			t.Fatalf("a failed merge must not fail the upgrade, got %v", result.Err)
		}
		if !strings.Contains(result.Detail, "merge-objectstorage-hobby") {
			t.Fatalf("the step must tell the user how to retry, got %q", result.Detail)
		}
		return
	}
	t.Fatal("no Merge object storage step")
}

func TestObjectStorageMergeWarningFollowsTheRecordedResult(t *testing.T) {
	for _, tc := range []struct {
		env  string
		warn bool
	}{
		{"OBJECTSTORAGE_MERGED=failed\n", true},
		{"OBJECTSTORAGE_MERGED=done\n", false},
		{"DOMAIN=example.com\n", false},
	} {
		t.Run(tc.env, func(t *testing.T) {
			t.Chdir(t.TempDir())
			if err := os.WriteFile(".env", []byte(tc.env), 0o600); err != nil {
				t.Fatal(err)
			}
			if got := GetObjectStorageMergeWarning() != ""; got != tc.warn {
				t.Fatalf("warning shown = %v, want %v", got, tc.warn)
			}
		})
	}
}
