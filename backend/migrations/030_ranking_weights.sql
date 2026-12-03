-- 排序权重版本：同一时刻至多一个 active（部分唯一索引保证）。
-- legacy-3-1 对应上线前的硬编码口径：标题命中 3 分、简介命中 1 分、
-- 同语种标题字面命中 1 分，归一化分母为 3 × 概念数。
CREATE TABLE ranking_weight_version (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    version_key text NOT NULL UNIQUE,
    label text NOT NULL DEFAULT '',
    title_weight numeric(6,2) NOT NULL DEFAULT 3 CHECK (title_weight > 0 AND title_weight <= 999),
    overview_weight numeric(6,2) NOT NULL DEFAULT 1 CHECK (overview_weight >= 0 AND overview_weight <= 999),
    literal_weight numeric(6,2) NOT NULL DEFAULT 1 CHECK (literal_weight >= 0 AND literal_weight <= 999),
    concept_scale numeric(6,2) NOT NULL DEFAULT 3 CHECK (concept_scale > 0 AND concept_scale <= 999),
    status text NOT NULL DEFAULT 'candidate' CHECK (status IN ('candidate', 'active', 'retired')),
    created_by text,
    created_at timestamptz NOT NULL DEFAULT now(),
    activated_at timestamptz
);

CREATE UNIQUE INDEX ranking_weight_active_one
    ON ranking_weight_version ((1)) WHERE status = 'active';

INSERT INTO ranking_weight_version
    (version_key, label, title_weight, overview_weight, literal_weight, concept_scale, status, created_by, activated_at)
VALUES
    ('legacy-3-1', '现行口径：标题 3 分 / 简介 1 分', 3, 1, 1, 3, 'active', 'system', now())
ON CONFLICT (version_key) DO NOTHING;

-- 每张对照单的命中结果记录它排队时使用的权重版本，便于追溯。
ALTER TABLE course_match ADD COLUMN IF NOT EXISTS weight_version_id
    bigint REFERENCES ranking_weight_version(id);

-- 一次权重评估：基线版本（旧/先上线版本）对候选版本（新/后切换版本），
-- 固定使用同一批已提交对照单、同一份目录与已审批词表快照。
CREATE TABLE weight_evaluation (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    evaluation_no text NOT NULL UNIQUE,
    baseline_version_id bigint NOT NULL REFERENCES ranking_weight_version(id),
    candidate_version_id bigint NOT NULL REFERENCES ranking_weight_version(id),
    sample_count integer NOT NULL CHECK (sample_count >= 0),
    sample_refs jsonb NOT NULL DEFAULT '[]'::jsonb,
    catalog_digest text NOT NULL,
    glossary_digest text NOT NULL,
    verdict text NOT NULL CHECK (verdict IN ('passed', 'rejected')),
    missed_count integer NOT NULL DEFAULT 0 CHECK (missed_count >= 0),
    dropped_count integer NOT NULL DEFAULT 0 CHECK (dropped_count >= 0),
    improved_count integer NOT NULL DEFAULT 0 CHECK (improved_count >= 0),
    unchanged_count integer NOT NULL DEFAULT 0 CHECK (unchanged_count >= 0),
    reasons jsonb NOT NULL DEFAULT '[]'::jsonb,
    created_by text,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX weight_evaluation_pair
    ON weight_evaluation (baseline_version_id, candidate_version_id, id DESC);

-- 逐单（每张已提交对照单）两边在“合格候选”中的名次。
-- rank 为 NULL 表示该版本的合格候选里没有选中课（漏掉）。
CREATE TABLE weight_evaluation_row (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    evaluation_id bigint NOT NULL REFERENCES weight_evaluation(id) ON DELETE CASCADE,
    request_id bigint NOT NULL REFERENCES equivalency_request(id),
    reference text NOT NULL,
    selected_course text NOT NULL REFERENCES partner_course(code),
    baseline_rank integer CHECK (baseline_rank IS NULL OR baseline_rank >= 1),
    candidate_rank integer CHECK (candidate_rank IS NULL OR candidate_rank >= 1),
    baseline_score numeric(6,3),
    candidate_score numeric(6,3),
    baseline_eligible_count integer NOT NULL DEFAULT 0,
    candidate_eligible_count integer NOT NULL DEFAULT 0,
    outcome text NOT NULL CHECK (outcome IN ('unchanged', 'improved', 'dropped', 'missed')),
    detail jsonb NOT NULL DEFAULT '{}'::jsonb,
    UNIQUE (evaluation_id, request_id)
);

CREATE INDEX weight_evaluation_row_request ON weight_evaluation_row (request_id);

-- 切换流水：成功切换留痕；被门禁拒绝的切换只产生审计事件与 409 响应。
CREATE TABLE ranking_weight_switch (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    target_version_id bigint NOT NULL REFERENCES ranking_weight_version(id),
    previous_version_id bigint REFERENCES ranking_weight_version(id),
    evaluation_id bigint REFERENCES weight_evaluation(id),
    actor text,
    created_at timestamptz NOT NULL DEFAULT now()
);
