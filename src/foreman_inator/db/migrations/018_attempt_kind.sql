-- 018_attempt_kind (#124): whether the model that ran an attempt is local or cloud, so
-- metrics can say which kind of model wrote an accepted change.
--
--   kind  'local' (this Mac) or 'cloud' (pay per use, within the spend caps): the model's
--         kind as its [[models]] entry says it when the attempt is created. The row keeps
--         it because `[[models]]` replaces the whole list: a model with accepted tickets
--         may no longer be in the config, and today's config cannot classify the attempts
--         it wrote. 'cloud' unless known otherwise: an attempt is never counted as local
--         on a guess.
--
-- Rows from before 018 are filled from the models that wrote them: inkling-2-mini and
-- qwen3.8-27b are local. glm, glm-small, claude-opus and claude-fable are cloud, as is
-- every other name (a model not in this map is never counted as local).
ALTER TABLE attempts ADD COLUMN kind TEXT NOT NULL DEFAULT 'cloud'
    CHECK (kind IN ('local', 'cloud'));
UPDATE attempts
SET kind = CASE WHEN model IN ('inkling-2-mini', 'qwen3.8-27b') THEN 'local' ELSE 'cloud' END;
