-- Перевод векторных колонок с float32 (vector) на float16 (halfvec):
-- экономия 50% дискового пространства и буферов PostgreSQL при сохранении точности F16-моделей (bge-m3).
ALTER TABLE projects
  ALTER COLUMN topic_embedding TYPE halfvec USING topic_embedding::halfvec;

ALTER TABLE items
  ALTER COLUMN embedding TYPE halfvec USING embedding::halfvec,
  ALTER COLUMN title_embedding TYPE halfvec USING title_embedding::halfvec;

ALTER TABLE clusters
  ALTER COLUMN centroid TYPE halfvec USING centroid::halfvec,
  ALTER COLUMN published_centroid TYPE halfvec USING published_centroid::halfvec;

ALTER TABLE editorial_examples
  ALTER COLUMN hook_embedding TYPE halfvec USING hook_embedding::halfvec;
