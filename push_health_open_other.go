//go:build !linux

package main

import (
	"errors"
	"os"
)

// The deployed service targets Linux. Other platforms can run local tests.
func openPushStatus(path string) (*os.File, error) {
	info, err := os.Lstat(path)
	if err != nil {
		return nil, err
	}
	if !info.Mode().IsRegular() {
		return nil, errors.New("invalid status file")
	}
	return os.Open(path)
}
