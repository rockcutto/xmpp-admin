//go:build linux

package main

import (
	"os"
	"syscall"
)

func openPushStatus(path string) (*os.File, error) {
	return os.OpenFile(path, os.O_RDONLY|syscall.O_NONBLOCK|syscall.O_NOFOLLOW, 0)
}
