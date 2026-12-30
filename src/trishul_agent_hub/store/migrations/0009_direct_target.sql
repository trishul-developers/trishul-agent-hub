-- 0009_direct_target: a headless participant may name its provider, model and effort directly.
--
-- Such an agent has no catalog profile: ``model`` (a key of the provider's models in providers.yaml) and
-- ``effort`` are set, and ``profile`` holds the label ``direct:<provider>/<model>/<effort>``, which no
-- catalog profile can have. Agents added with a profile keep both columns NULL.

ALTER TABLE agents ADD COLUMN model TEXT;
ALTER TABLE agents ADD COLUMN effort TEXT;
