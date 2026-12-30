-- 0008_project_lifecycle: projects can be corrected and retired (project_update, project_remove).
--
-- A project row gets a version (every change takes expected_version) and a retired state. A retired
-- project keeps its row, its tasks, roles and participants; only its name and root are freed so a later
-- project_register may take them: ``name`` is renamed to ``<name>~<id>`` (that form can never be
-- registered) and the original is kept in ``former_name``; ``root`` becomes NULL.

ALTER TABLE projects ADD COLUMN version INTEGER NOT NULL DEFAULT 1;
ALTER TABLE projects ADD COLUMN retired_at TEXT;
ALTER TABLE projects ADD COLUMN former_name TEXT;
