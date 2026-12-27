package githubread

import (
	"encoding/json"
	"os"
	"testing"

	"github.com/PostHog/posthog/products/tasks/services/egress-proxy/internal/identity"
)

func TestPythonExecutorContract(t *testing.T) {
	data, err := os.ReadFile("testdata/executor-contract.json")
	if err != nil {
		t.Fatal(err)
	}
	var contract struct {
		Issued       int64
		Region       string
		Key          string
		Registration identity.Registration
		Cases        []struct {
			Request string
			Token   string
			Result  json.RawMessage
		}
	}
	if err := json.Unmarshal(data, &contract); err != nil {
		t.Fatal(err)
	}
	client := &Client{region: contract.Region, keys: [][]byte{[]byte(contract.Key)}}
	for _, entry := range contract.Cases {
		request, err := Parse([]byte(entry.Request))
		if err != nil {
			t.Fatal(err)
		}
		t.Run(request.Operation, func(t *testing.T) {
			body, err := json.Marshal(request)
			if err != nil || string(body) != entry.Request {
				t.Fatalf("request contract changed: %s (%v)", body, err)
			}
			token, err := client.token(body, contract.Registration, request, contract.Issued)
			if err != nil || token != entry.Token {
				t.Fatalf("signed request contract changed: %v", err)
			}
			result, err := parseResult(entry.Result)
			if err != nil || result.Operation != request.Operation || result.Repository != request.Repository {
				t.Fatalf("Python result contract changed: %+v (%v)", result, err)
			}
		})
	}
}
