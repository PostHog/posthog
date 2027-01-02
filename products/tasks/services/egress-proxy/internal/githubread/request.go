package githubread

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"regexp"
	"strings"
)

var ErrInvalidRequest = errors.New("invalid GitHub read request")

type Request struct {
	Operation  string  `json:"operation"`
	Repository string  `json:"repository"`
	PullNumber *int    `json:"pull_number,omitempty"`
	State      *string `json:"state,omitempty"`
	Page       *int    `json:"page,omitempty"`
	PerPage    *int    `json:"per_page,omitempty"`
}

var (
	ownerPart = regexp.MustCompile(`^[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?$`)
	repoPart  = regexp.MustCompile(`^[a-z0-9_.-]{1,100}$`)
)

func Parse(body []byte) (Request, error) {
	if len(body) == 0 || len(body) > 4<<10 || !json.Valid(body) {
		return Request{}, ErrInvalidRequest
	}
	decoder := json.NewDecoder(bytes.NewReader(body))
	first, err := decoder.Token()
	if err != nil || first != json.Delim('{') {
		return Request{}, ErrInvalidRequest
	}
	seen := make(map[string]bool)
	for decoder.More() {
		token, err := decoder.Token()
		key, ok := token.(string)
		if err != nil || !ok || seen[key] {
			return Request{}, ErrInvalidRequest
		}
		seen[key] = true
		switch key {
		case "operation", "repository", "pull_number", "state", "page", "per_page":
		default:
			return Request{}, ErrInvalidRequest
		}
		var value json.RawMessage
		if decoder.Decode(&value) != nil || bytes.Equal(bytes.TrimSpace(value), []byte("null")) {
			return Request{}, ErrInvalidRequest
		}
	}
	if _, err := decoder.Token(); err != nil {
		return Request{}, ErrInvalidRequest
	}
	if _, err := decoder.Token(); err != io.EOF {
		return Request{}, ErrInvalidRequest
	}
	var request Request
	if json.Unmarshal(body, &request) != nil || request.validate() != nil {
		return Request{}, ErrInvalidRequest
	}
	return request, nil
}

func (r *Request) validate() error {
	parts := strings.Split(r.Repository, "/")
	if len(parts) != 2 || !ownerPart.MatchString(parts[0]) || !repoPart.MatchString(parts[1]) || parts[1] == "." || parts[1] == ".." || strings.HasSuffix(parts[1], ".git") || r.Repository != strings.ToLower(r.Repository) {
		return ErrInvalidRequest
	}
	switch r.Operation {
	case "pull_request_get":
		if r.PullNumber == nil || *r.PullNumber <= 0 || int64(*r.PullNumber) > 1<<31-1 || r.State != nil || r.Page != nil || r.PerPage != nil {
			return ErrInvalidRequest
		}
	case "pull_request_list":
		if r.PullNumber != nil {
			return ErrInvalidRequest
		}
		if r.State == nil {
			value := "all"
			r.State = &value
		}
		if *r.State != "open" && *r.State != "closed" && *r.State != "all" {
			return ErrInvalidRequest
		}
		if r.Page == nil {
			value := 1
			r.Page = &value
		}
		if r.PerPage == nil {
			value := 30
			r.PerPage = &value
		}
		if *r.Page < 1 || *r.Page > 100 || *r.PerPage < 1 || *r.PerPage > 100 {
			return ErrInvalidRequest
		}
	default:
		return ErrInvalidRequest
	}
	return nil
}
