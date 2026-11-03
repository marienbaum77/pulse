ALTER TABLE projects ADD COLUMN IF NOT EXISTS interest_mode text NOT NULL DEFAULT 'llm' CHECK (interest_mode IN ('llm', 'local'));
