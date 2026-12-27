package core

import (
	"bytes"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"time"
)

const (
	geoIPURL = "https://mmdbcdn.posthog.net/"
	shareDir = "./share"
	mmdbFile = "./share/GeoLite2-City.mmdb"
	jsonFile = "./share/GeoLite2-City.json"

	// A MaxMind DB file ends with a metadata section that starts with this marker, and the format
	// limits that section to 128 KiB. A file cut short loses the marker.
	mmdbMetadataMarker  = "\xab\xcd\xefMaxMind.com"
	mmdbMetadataMaxSize = 128 * 1024
)

func DownloadGeoIP() error {
	logger := GetLogger()
	logger.Debug("DownloadGeoIP: shareDir=%s, mmdbFile=%s", shareDir, mmdbFile)

	if err := os.MkdirAll(shareDir, 0755); err != nil {
		logger.Debug("Failed to create share directory: %v", err)
		return fmt.Errorf("failed to create share directory: %w", err)
	}

	if GeoIPExists() {
		logger.Debug("GeoIP database already exists at %s", mmdbFile)
		logger.WriteString("GeoIP database already exists\n")
		return nil
	}

	if err := installGeoIPDeps(); err != nil {
		logger.Debug("Failed to install GeoIP deps: %v", err)
		return err
	}

	logger.WriteString("Downloading GeoIP database...\n")
	logger.Debug("Downloading from %s", geoIPURL)
	// The download goes into a new private directory and moves to mmdbFile by rename, so mmdbFile
	// never holds a partial file. The directory is in shareDir because a rename cannot cross
	// filesystems, and being new it holds nothing for brotli to overwrite or follow.
	tmpDir, err := os.MkdirTemp(shareDir, ".geoip-download-")
	if err != nil {
		return fmt.Errorf("failed to create a temporary directory for the GeoIP database: %w", err)
	}
	defer func() { _ = os.RemoveAll(tmpDir) }()
	mmdbTmpFile := filepath.Join(tmpDir, "GeoLite2-City.mmdb")
	cmd := exec.Command("sh", "-c",
		fmt.Sprintf("curl -L --fail '%s' --http1.1 | brotli --decompress --output=%s", geoIPURL, mmdbTmpFile))
	if err := cmd.Run(); err != nil {
		logger.Debug("GeoIP download failed: %v", err)
		return fmt.Errorf("failed to download GeoIP database: %w", err)
	}
	if !isCompleteMMDB(mmdbTmpFile) {
		return fmt.Errorf("failed to download GeoIP database: the downloaded file is incomplete")
	}
	if err := os.Chmod(mmdbTmpFile, 0644); err != nil {
		return fmt.Errorf("failed to set permissions on GeoIP database: %w", err)
	}
	if err := os.Rename(mmdbTmpFile, mmdbFile); err != nil {
		return fmt.Errorf("failed to move GeoIP database into place: %w", err)
	}
	logger.WriteString("GeoIP database downloaded\n")

	jsonContent := fmt.Sprintf(`{"date": "%s"}`, time.Now().Format("2006-01-02"))
	if err := os.WriteFile(jsonFile, []byte(jsonContent), 0644); err != nil {
		logger.Debug("Failed to write GeoIP metadata: %v", err)
		return fmt.Errorf("failed to write GeoIP metadata: %w", err)
	}

	if err := os.Chmod(jsonFile, 0644); err != nil {
		return fmt.Errorf("failed to set permissions on GeoIP metadata: %w", err)
	}

	return nil
}

func installGeoIPDeps() error {
	logger := GetLogger()
	if _, err := exec.LookPath("brotli"); err == nil {
		logger.Debug("brotli already installed")
		return nil
	}
	if err := RequireRoot("install GeoIP dependencies"); err != nil {
		return err
	}
	if err := exec.Command("apt-get", "update").Run(); err != nil {
		return fmt.Errorf("failed to update apt cache: %w", err)
	}
	logger.Debug("Installing brotli")
	cmd := exec.Command("apt-get", "install", "-y", "--no-install-recommends", "brotli")
	if err := cmd.Run(); err != nil {
		return fmt.Errorf("failed to install brotli: %w", err)
	}
	return nil
}

// GeoIPExists reports whether the GeoIP database is complete. feature-flags exits when it cannot
// open the database, and an earlier failed download can leave an empty or cut-off file.
func GeoIPExists() bool {
	return isCompleteMMDB(mmdbFile)
}

func isCompleteMMDB(path string) bool {
	f, err := os.Open(path)
	if err != nil {
		return false
	}
	defer func() { _ = f.Close() }()
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() {
		return false
	}
	start := max(info.Size()-mmdbMetadataMaxSize, 0)
	tail := make([]byte, info.Size()-start)
	if _, err := f.ReadAt(tail, start); err != nil {
		return false
	}
	return bytes.Contains(tail, []byte(mmdbMetadataMarker))
}
