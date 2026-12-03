package gitread

import (
	"context"
	"net/http"
	"sync"
	"time"
)

func maintainLease(parent context.Context, w http.ResponseWriter, expires time.Time, renewalBudget time.Duration, renew func(context.Context) (time.Time, error)) (context.Context, func(), error) {
	hardDeadline, ok := parent.Deadline()
	if !ok || !time.Now().Before(expires) {
		return nil, nil, ErrDenied
	}
	if hardDeadline.Before(expires) {
		expires = hardDeadline
	}
	controller := http.NewResponseController(w)
	setDeadline := func(deadline time.Time) error {
		if controller.SetReadDeadline(deadline) != nil || controller.SetWriteDeadline(deadline) != nil {
			return ErrUnavailable
		}
		return nil
	}
	if err := setDeadline(expires); err != nil {
		return nil, nil, err
	}
	ctx, cancel := context.WithCancelCause(parent)
	var mu sync.Mutex
	expiry := time.AfterFunc(time.Until(expires), func() {
		mu.Lock()
		defer mu.Unlock()
		if !time.Now().Before(expires) {
			cancel(ErrDenied)
		}
	})
	done := make(chan struct{})
	go func() {
		defer close(done)
		for {
			mu.Lock()
			deadline := expires
			mu.Unlock()
			delay := 10 * time.Second
			if deadline.Before(hardDeadline) {
				remaining := time.Until(deadline)
				delay = max(100*time.Millisecond, min(delay, remaining/2, remaining-renewalBudget))
			}
			timer := time.NewTimer(delay)
			select {
			case <-ctx.Done():
				timer.Stop()
				return
			case <-timer.C:
			}
			lookup, stop := context.WithDeadline(ctx, deadline)
			fresh, err := renew(lookup)
			stop()
			mu.Lock()
			if err == nil && (!time.Now().Before(expires) || !time.Now().Before(fresh)) {
				err = ErrDenied
			}
			if hardDeadline.Before(fresh) {
				fresh = hardDeadline
			}
			if err == nil && ctx.Err() == nil {
				err = setDeadline(fresh)
				if err == nil {
					expires = fresh
					expiry.Reset(time.Until(expires))
				}
			}
			if err != nil && ctx.Err() == nil {
				cancel(err)
				_ = setDeadline(time.Now())
			}
			mu.Unlock()
			if err != nil || ctx.Err() != nil {
				return
			}
		}
	}()
	return ctx, func() {
		cancel(context.Canceled)
		mu.Lock()
		expiry.Stop()
		mu.Unlock()
		<-done
	}, nil
}
