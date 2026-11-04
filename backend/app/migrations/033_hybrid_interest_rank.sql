ALTER TABLE projects DROP CONSTRAINT IF EXISTS projects_interest_mode_check;
ALTER TABLE projects ADD CONSTRAINT projects_interest_mode_check CHECK (interest_mode IN ('llm', 'hybrid', 'local'));
ALTER TABLE clusters ADD COLUMN IF NOT EXISTS interest_rank real;
