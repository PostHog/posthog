package core

import "testing"

func TestDecodeStoredSetting(t *testing.T) {
	cases := map[string]string{
		`"smtp.example.com"`:           "smtp.example.com",
		`"PostHog <hey@example.com>"`:  "PostHog <hey@example.com>",
		`"p\u00e4ss\tword"`:            "p\u00e4ss\tword",
		`587`:                          "587",
		`true`:                         "true",
		`"910200304849.3717532025908"`: "910200304849.3717532025908",
		`910200304849.3717532025908`:   "910200304849.3717532025908",
		`587 trailing`:                 "587 trailing",
		`bare-value`:                   "bare-value",
		`null`:                         "",
	}
	for raw, want := range cases {
		if got := decodeStoredSetting(raw); got != want {
			t.Errorf("decodeStoredSetting(%q) = %q, want %q", raw, got, want)
		}
	}
}
