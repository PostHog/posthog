import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { type RetryOptions, retry } from "./retry";

describe("retry", () => {
  it("returns result on first success", async () => {
    const fn = vi.fn().mockResolvedValue("success");

    const result = await retry(fn);

    expect(result).toBe("success");
    expect(fn).toHaveBeenCalledTimes(1);
  });

  it("retries on transient error and succeeds", async () => {
    const fn = vi
      .fn()
      .mockRejectedValueOnce(new Error("network error"))
      .mockResolvedValue("success");

    const result = await retry(fn, { baseDelayMs: 1 });

    expect(result).toBe("success");
    expect(fn).toHaveBeenCalledTimes(2);
  });

  it("throws after max attempts", async () => {
    const fn = vi.fn().mockRejectedValue(new Error("network error"));

    await expect(retry(fn, { maxAttempts: 3, baseDelayMs: 1 })).rejects.toThrow(
      "network error",
    );

    expect(fn).toHaveBeenCalledTimes(3);
  });

  it("does not retry on non-transient error", async () => {
    const fn = vi.fn().mockRejectedValue(new Error("validation failed"));

    await expect(retry(fn, { baseDelayMs: 1 })).rejects.toThrow(
      "validation failed",
    );

    expect(fn).toHaveBeenCalledTimes(1);
  });

  it("respects custom shouldRetry", async () => {
    const fn = vi
      .fn()
      .mockRejectedValueOnce(new Error("custom error"))
      .mockResolvedValue("success");

    const result = await retry(fn, {
      baseDelayMs: 1,
      shouldRetry: (err) => err.message === "custom error",
    });

    expect(result).toBe("success");
    expect(fn).toHaveBeenCalledTimes(2);
  });

  describe("backoff", () => {
    beforeEach(() => {
      vi.useFakeTimers();
    });

    afterEach(() => {
      vi.useRealTimers();
    });

    async function retryDelays(
      failures: number,
      options: RetryOptions,
    ): Promise<number[]> {
      const attemptTimes: number[] = [];
      const fn = async () => {
        attemptTimes.push(Date.now());
        if (attemptTimes.length <= failures) {
          throw new Error("timeout");
        }
        return "success";
      };

      const result = retry(fn, options);
      await vi.runAllTimersAsync();
      await expect(result).resolves.toBe("success");

      return attemptTimes.slice(1).map((time, i) => time - attemptTimes[i]);
    }

    it("uses exponential backoff", async () => {
      const delays = await retryDelays(3, {
        maxAttempts: 4,
        baseDelayMs: 50,
        maxDelayMs: 1000,
      });

      expect(delays).toEqual([50, 100, 200]);
    });

    it("caps delay at maxDelayMs", async () => {
      const delays = await retryDelays(3, {
        maxAttempts: 4,
        baseDelayMs: 100,
        maxDelayMs: 150,
      });

      expect(delays).toEqual([100, 150, 150]);
    });
  });

  it("retries on 429 rate limit", async () => {
    const fn = vi
      .fn()
      .mockRejectedValueOnce(new Error("429 Too Many Requests"))
      .mockResolvedValue("success");

    const result = await retry(fn, { baseDelayMs: 1 });

    expect(result).toBe("success");
    expect(fn).toHaveBeenCalledTimes(2);
  });

  it("retries on 502/503 server errors", async () => {
    const fn = vi
      .fn()
      .mockRejectedValueOnce(new Error("502 Bad Gateway"))
      .mockRejectedValueOnce(new Error("503 Service Unavailable"))
      .mockResolvedValue("success");

    const result = await retry(fn, { baseDelayMs: 1 });

    expect(result).toBe("success");
    expect(fn).toHaveBeenCalledTimes(3);
  });

  it("converts non-Error throws to Error", async () => {
    const fn = vi.fn().mockRejectedValue("string error");

    await expect(retry(fn, { maxAttempts: 1 })).rejects.toThrow("string error");
  });
});
