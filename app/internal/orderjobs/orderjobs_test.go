package orderjobs

import (
	"encoding/json"
	"testing"
	"uuid"
)

// The kind and the JSON of the arguments are what queued jobs hold in the
// database, so a change here would strand them.
func TestProcessOrderAsStored(t *testing.T) {
	id := uuid.MustParse("019a2b3c-4d5e-7f60-8a9b-0c1d2e3f4a5b")
	args, err := json.Marshal(ProcessOrder{OrderID: id})
	if err != nil {
		t.Fatal(err)
	}
	if got, want := string(args), `{"order_id":"019a2b3c-4d5e-7f60-8a9b-0c1d2e3f4a5b"}`; got != want {
		t.Errorf("args = %s, want %s", got, want)
	}
	if got := (ProcessOrder{}).Kind(); got != "process_order" {
		t.Errorf("kind = %q, want process_order", got)
	}
	var back ProcessOrder
	if err := json.Unmarshal(args, &back); err != nil || back.OrderID != id {
		t.Errorf("round trip = %v, %v; want %s", back.OrderID, err, id)
	}
}
