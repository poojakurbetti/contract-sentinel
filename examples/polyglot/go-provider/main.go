// product-service written in Go (standard library only).
//
// It shows that ContractSentinel verifies providers written in any language: the
// verifier only speaks HTTP, and provider states / messages use two plain HTTP
// hooks.
//
//	PORT=8102 go run .
//	contractsentinel verify ../../demo/contracts/web-shop--product-service.yaml \
//	  --base-url http://127.0.0.1:8102 \
//	  --state-url http://127.0.0.1:8102/_contract/state \
//	  --message-url http://127.0.0.1:8102/_contract/messages
package main

import (
	"encoding/json"
	"fmt"
	"log"
	"net/http"
	"os"
	"regexp"
	"sort"
	"strconv"
	"sync"
	"time"
)

// Product uses pointers for fields that may be absent or null, so the JSON
// matches the contract exactly (discount: present but null; description: absent).
type Product struct {
	ID          int      `json:"id"`
	Name        string   `json:"name"`
	Price       float64  `json:"price"`
	Currency    string   `json:"currency"`
	Category    string   `json:"category"`
	Tags        []string `json:"tags"`
	Discount    *float64 `json:"discount"`
	Description *string  `json:"description,omitempty"`
	CreatedAt   string   `json:"created_at"`
}

type store struct {
	mu       sync.Mutex
	products map[int]Product
}

func strPtr(s string) *string     { return &s }
func floatPtr(f float64) *float64 { return &f }

func seed() map[int]Product {
	return map[int]Product{
		10: {ID: 10, Name: "Desk lamp", Price: 24.99, Currency: "EUR", Category: "lighting",
			Tags: []string{"home", "office"}, Description: strPtr("Adjustable LED desk lamp"), CreatedAt: "2026-01-15T09:30:00Z"},
		11: {ID: 11, Name: "Floor lamp", Price: 89.0, Currency: "EUR", Category: "lighting",
			Tags: []string{"home"}, Discount: floatPtr(10), CreatedAt: "2026-02-02T14:00:00Z"},
		12: {ID: 12, Name: "Oak desk", Price: 349.0, Currency: "USD", Category: "furniture",
			Tags: []string{}, CreatedAt: "2026-02-20T08:15:00Z"},
	}
}

func (s *store) reset() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.products = seed()
}

func (s *store) create(name string, price float64, currency, category string) Product {
	s.mu.Lock()
	defer s.mu.Unlock()
	id := 99
	for k := range s.products {
		if k > id {
			id = k
		}
	}
	id++
	p := Product{ID: id, Name: name, Price: price, Currency: currency, Category: category,
		Tags: []string{}, CreatedAt: time.Now().UTC().Format(time.RFC3339)}
	s.products[id] = p
	return p
}

func writeJSON(w http.ResponseWriter, status int, body any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(body)
}

var productPath = regexp.MustCompile(`^/products/(\d+)$`)
var currencies = map[string]bool{"EUR": true, "USD": true, "GBP": true}

func main() {
	s := &store{}
	s.reset()

	http.HandleFunc("/products", func(w http.ResponseWriter, r *http.Request) {
		switch r.Method {
		case http.MethodGet:
			category := r.URL.Query().Get("category")
			s.mu.Lock()
			items := []Product{}
			for _, p := range s.products {
				if category == "" || p.Category == category {
					items = append(items, p)
				}
			}
			s.mu.Unlock()
			sort.Slice(items, func(i, j int) bool { return items[i].ID < items[j].ID })
			writeJSON(w, 200, map[string]any{"items": items, "total": len(items)})
		case http.MethodPost:
			var body struct {
				Name     string   `json:"name"`
				Price    *float64 `json:"price"`
				Currency string   `json:"currency"`
				Category *string  `json:"category"`
			}
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
				writeJSON(w, 422, map[string]string{"error": "request body must be JSON"})
				return
			}
			if body.Name == "" || body.Price == nil || *body.Price < 0 || !currencies[body.Currency] || body.Category == nil {
				writeJSON(w, 422, map[string]string{"error": "invalid product"})
				return
			}
			p := s.create(body.Name, *body.Price, body.Currency, *body.Category)
			w.Header().Set("Location", fmt.Sprintf("/products/%d", p.ID))
			writeJSON(w, 201, p)
		default:
			writeJSON(w, 405, map[string]string{"error": "method not allowed"})
		}
	})

	http.HandleFunc("/products/", func(w http.ResponseWriter, r *http.Request) {
		m := productPath.FindStringSubmatch(r.URL.Path)
		if m == nil || r.Method != http.MethodGet {
			writeJSON(w, 404, map[string]string{"error": "not found"})
			return
		}
		id, _ := strconv.Atoi(m[1])
		s.mu.Lock()
		p, ok := s.products[id]
		s.mu.Unlock()
		if !ok {
			writeJSON(w, 404, map[string]string{"error": fmt.Sprintf("product %d not found", id)})
			return
		}
		writeJSON(w, 200, p)
	})

	// --- ContractSentinel hooks (test environments only) ---------------------------
	http.HandleFunc("/_contract/state", func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Action string         `json:"action"`
			State  string         `json:"state"`
			Params map[string]any `json:"params"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		if body.Action == "teardown" {
			s.reset()
			writeJSON(w, 200, map[string]bool{"ok": true})
			return
		}
		intParam := func(name string, def int) int {
			if v, ok := body.Params[name].(float64); ok {
				return int(v)
			}
			return def
		}
		switch body.State {
		case "products exist":
			// the seed data already has lighting products
		case "product exists":
			id := intParam("id", 10)
			s.mu.Lock()
			if _, ok := s.products[id]; !ok {
				p := seed()[10]
				p.ID = id
				s.products[id] = p
			}
			s.mu.Unlock()
		case "product does not exist":
			s.mu.Lock()
			delete(s.products, intParam("id", 999))
			s.mu.Unlock()
		default:
			writeJSON(w, 400, map[string]string{"error": fmt.Sprintf("unknown provider state %q", body.State)})
			return
		}
		writeJSON(w, 200, map[string]any{"ok": true, "state": body.State})
	})

	http.HandleFunc("/_contract/messages", func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			ID string `json:"id"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		if body.ID != "product-price-changed" {
			writeJSON(w, 404, map[string]string{"error": "no producer for " + body.ID})
			return
		}
		s.mu.Lock()
		p := s.products[10]
		s.mu.Unlock()
		writeJSON(w, 200, map[string]any{
			"payload": map[string]any{"productId": p.ID, "oldPrice": p.Price, "newPrice": 19.99,
				"currency": p.Currency, "changedAt": time.Now().UTC().Format(time.RFC3339)},
			"metadata": map[string]string{"contentType": "application/json"},
		})
	})

	port := os.Getenv("PORT")
	if port == "" {
		port = "8102"
	}
	log.Printf("go product-service listening on http://127.0.0.1:%s", port)
	log.Fatal(http.ListenAndServe("127.0.0.1:"+port, nil))
}
