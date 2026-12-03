package core

import (
	"errors"
	"strings"
	"testing"
)

func TestFailedObjectStorageMergeDoesNotFailTheUpgrade(t *testing.T) {
	original := mergeObjectStorage
	t.Cleanup(func() { mergeObjectStorage = original })
	mergeObjectStorage = func() error { return errors.New("exit status 1") }

	for _, step := range GetInstallSteps() {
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
