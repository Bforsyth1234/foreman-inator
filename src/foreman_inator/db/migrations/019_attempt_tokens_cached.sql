-- 019_attempt_tokens_cached: how many of an attempt's input tokens the provider read from
-- its prompt cache, so the per-attempt input-token limit can count only the rest.
--
--   tokens_cached  part of `tokens_in` (never more than it): input tokens the provider
--                  reported as read from its prompt cache (Z.ai GLM's
--                  `prompt_tokens_details.cached_tokens`, Anthropic's
--                  `cache_read_input_tokens`). A writer re-sends the whole conversation on
--                  every call, so most of a long attempt's `tokens_in` is the same text
--                  read from the cache again; the limit is meant for new text.
--
-- Rows from before 019 keep 0: the split was not stored, so all their input counts as
-- uncached, as it did when they ran.
ALTER TABLE attempts ADD COLUMN tokens_cached INTEGER NOT NULL DEFAULT 0
    CHECK (tokens_cached >= 0);
