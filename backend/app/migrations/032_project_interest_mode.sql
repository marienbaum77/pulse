ALTER TABLE projects ADD COLUMN IF NOT EXISTS interest_mode text NOT NULL DEFAULT 'llm' CHECK (interest_mode IN ('llm', 'local'));
ALTER TABLE editorial_examples DROP CONSTRAINT IF EXISTS editorial_examples_source_kind_check;
ALTER TABLE editorial_examples ADD CONSTRAINT editorial_examples_source_kind_check CHECK (source_kind IN (
  'reference_channel', 'reference_ad', 'reference_weak',
  'editor_approved', 'editor_rejected', 'stream_unlabeled', 'auto_published'
));

