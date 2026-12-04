CREATE SCHEMA agent_workbench;
REVOKE ALL ON SCHEMA agent_workbench FROM PUBLIC;
GRANT USAGE ON SCHEMA agent_workbench TO scholar_runtime;

CREATE TABLE agent_workbench.approvals (
	id UUID DEFAULT gen_random_uuid() NOT NULL, 
	owner_id UUID NOT NULL, 
	project_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	root_id UUID NOT NULL, 
	node_id UUID, 
	request JSONB DEFAULT '{}'::jsonb NOT NULL, 
	response JSONB DEFAULT '{}'::jsonb NOT NULL, 
	status TEXT DEFAULT 'pending' NOT NULL, 
	expires_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id)
)

;
ALTER TABLE agent_workbench.approvals ADD CONSTRAINT approvals_project FOREIGN KEY(owner_id,project_id) REFERENCES scholar.projects(owner_id,id);
ALTER TABLE agent_workbench.approvals ADD CONSTRAINT approvals_scope UNIQUE(owner_id,project_id,id);
ALTER TABLE agent_workbench.approvals ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent_workbench.approvals FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant ON agent_workbench.approvals USING (owner_id = nullif(current_setting('app.owner_id',true),'')::uuid) WITH CHECK (owner_id = nullif(current_setting('app.owner_id',true),'')::uuid);
GRANT SELECT,INSERT,UPDATE ON agent_workbench.approvals TO scholar_runtime;

CREATE TABLE agent_workbench.calls (
	id UUID DEFAULT gen_random_uuid() NOT NULL, 
	owner_id UUID NOT NULL, 
	project_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	root_id UUID NOT NULL, 
	node_id UUID, 
	intent TEXT NOT NULL, 
	kind TEXT NOT NULL, 
	name TEXT NOT NULL, 
	input_hash VARCHAR(64) NOT NULL, 
	status TEXT DEFAULT 'reserved' NOT NULL, 
	result JSONB DEFAULT '{}'::jsonb NOT NULL, 
	usage JSONB DEFAULT '{}'::jsonb NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (root_id, intent)
)

;
ALTER TABLE agent_workbench.calls ADD CONSTRAINT calls_project FOREIGN KEY(owner_id,project_id) REFERENCES scholar.projects(owner_id,id);
ALTER TABLE agent_workbench.calls ADD CONSTRAINT calls_scope UNIQUE(owner_id,project_id,id);
ALTER TABLE agent_workbench.calls ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent_workbench.calls FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant ON agent_workbench.calls USING (owner_id = nullif(current_setting('app.owner_id',true),'')::uuid) WITH CHECK (owner_id = nullif(current_setting('app.owner_id',true),'')::uuid);
GRANT SELECT,INSERT,UPDATE ON agent_workbench.calls TO scholar_runtime;

CREATE TABLE agent_workbench.deliverables (
	id UUID DEFAULT gen_random_uuid() NOT NULL, 
	owner_id UUID NOT NULL, 
	project_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	root_id UUID NOT NULL, 
	node_id UUID NOT NULL, 
	kind TEXT NOT NULL, 
	body JSONB DEFAULT '{}'::jsonb NOT NULL, 
	inputs JSONB DEFAULT '[]'::jsonb NOT NULL, 
	sources JSONB DEFAULT '[]'::jsonb NOT NULL, 
	review TEXT DEFAULT 'unreviewed' NOT NULL, 
	content_hash VARCHAR(64) NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (root_id, node_id)
)

;
ALTER TABLE agent_workbench.deliverables ADD CONSTRAINT deliverables_project FOREIGN KEY(owner_id,project_id) REFERENCES scholar.projects(owner_id,id);
ALTER TABLE agent_workbench.deliverables ADD CONSTRAINT deliverables_scope UNIQUE(owner_id,project_id,id);
ALTER TABLE agent_workbench.deliverables ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent_workbench.deliverables FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant ON agent_workbench.deliverables USING (owner_id = nullif(current_setting('app.owner_id',true),'')::uuid) WITH CHECK (owner_id = nullif(current_setting('app.owner_id',true),'')::uuid);
GRANT SELECT,INSERT,UPDATE ON agent_workbench.deliverables TO scholar_runtime;

CREATE TABLE agent_workbench.executions (
	id UUID DEFAULT gen_random_uuid() NOT NULL, 
	owner_id UUID NOT NULL, 
	project_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	session_id UUID NOT NULL, 
	goal TEXT NOT NULL, 
	state TEXT DEFAULT 'queued' NOT NULL, 
	plan JSONB DEFAULT '{}'::jsonb NOT NULL, 
	policy JSONB DEFAULT '{}'::jsonb NOT NULL, 
	sources JSONB DEFAULT '[]'::jsonb NOT NULL, 
	constraints JSONB DEFAULT '{}'::jsonb NOT NULL, 
	memory_snapshot JSONB DEFAULT '[]'::jsonb NOT NULL, 
	context JSONB DEFAULT '{}'::jsonb NOT NULL, 
	metrics JSONB DEFAULT '{}'::jsonb NOT NULL, 
	model_used INTEGER DEFAULT '0' NOT NULL, 
	tool_used INTEGER DEFAULT '0' NOT NULL, 
	revision INTEGER DEFAULT '0' NOT NULL, 
	started_at TIMESTAMP WITH TIME ZONE, 
	deadline TIMESTAMP WITH TIME ZONE, 
	predecessor_id UUID, 
	error JSONB DEFAULT '{}'::jsonb NOT NULL, 
	PRIMARY KEY (id)
)

;
ALTER TABLE agent_workbench.executions ADD CONSTRAINT executions_project FOREIGN KEY(owner_id,project_id) REFERENCES scholar.projects(owner_id,id);
ALTER TABLE agent_workbench.executions ADD CONSTRAINT executions_scope UNIQUE(owner_id,project_id,id);
ALTER TABLE agent_workbench.executions ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent_workbench.executions FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant ON agent_workbench.executions USING (owner_id = nullif(current_setting('app.owner_id',true),'')::uuid) WITH CHECK (owner_id = nullif(current_setting('app.owner_id',true),'')::uuid);
GRANT SELECT,INSERT,UPDATE ON agent_workbench.executions TO scholar_runtime;

CREATE TABLE agent_workbench.memories (
	id UUID DEFAULT gen_random_uuid() NOT NULL, 
	owner_id UUID NOT NULL, 
	project_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	kind TEXT NOT NULL, 
	subject TEXT NOT NULL, 
	body JSONB DEFAULT '{}'::jsonb NOT NULL, 
	sources JSONB DEFAULT '[]'::jsonb NOT NULL, 
	revision INTEGER DEFAULT '1' NOT NULL, 
	active BOOLEAN DEFAULT 'true' NOT NULL, 
	previous_id UUID, 
	PRIMARY KEY (id)
)

;
ALTER TABLE agent_workbench.memories ADD CONSTRAINT memories_project FOREIGN KEY(owner_id,project_id) REFERENCES scholar.projects(owner_id,id);
ALTER TABLE agent_workbench.memories ADD CONSTRAINT memories_scope UNIQUE(owner_id,project_id,id);
ALTER TABLE agent_workbench.memories ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent_workbench.memories FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant ON agent_workbench.memories USING (owner_id = nullif(current_setting('app.owner_id',true),'')::uuid) WITH CHECK (owner_id = nullif(current_setting('app.owner_id',true),'')::uuid);
GRANT SELECT,INSERT,UPDATE ON agent_workbench.memories TO scholar_runtime;

CREATE TABLE agent_workbench.nodes (
	id UUID DEFAULT gen_random_uuid() NOT NULL, 
	owner_id UUID NOT NULL, 
	project_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	root_id UUID NOT NULL, 
	key TEXT NOT NULL, 
	capability TEXT NOT NULL, 
	role TEXT NOT NULL, 
	dependencies JSONB DEFAULT '[]'::jsonb NOT NULL, 
	inputs JSONB DEFAULT '{}'::jsonb NOT NULL, 
	output JSONB DEFAULT '{}'::jsonb NOT NULL, 
	error JSONB DEFAULT '{}'::jsonb NOT NULL, 
	status TEXT DEFAULT 'pending' NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (root_id, key)
)

;
ALTER TABLE agent_workbench.nodes ADD CONSTRAINT nodes_project FOREIGN KEY(owner_id,project_id) REFERENCES scholar.projects(owner_id,id);
ALTER TABLE agent_workbench.nodes ADD CONSTRAINT nodes_scope UNIQUE(owner_id,project_id,id);
ALTER TABLE agent_workbench.nodes ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent_workbench.nodes FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant ON agent_workbench.nodes USING (owner_id = nullif(current_setting('app.owner_id',true),'')::uuid) WITH CHECK (owner_id = nullif(current_setting('app.owner_id',true),'')::uuid);
GRANT SELECT,INSERT,UPDATE ON agent_workbench.nodes TO scholar_runtime;

CREATE TABLE agent_workbench.sessions (
	id UUID DEFAULT gen_random_uuid() NOT NULL, 
	owner_id UUID NOT NULL, 
	project_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	context JSONB DEFAULT '{}'::jsonb NOT NULL, 
	revision INTEGER DEFAULT '0' NOT NULL, 
	PRIMARY KEY (id)
)

;
ALTER TABLE agent_workbench.sessions ADD CONSTRAINT sessions_project FOREIGN KEY(owner_id,project_id) REFERENCES scholar.projects(owner_id,id);
ALTER TABLE agent_workbench.sessions ADD CONSTRAINT sessions_scope UNIQUE(owner_id,project_id,id);
ALTER TABLE agent_workbench.sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent_workbench.sessions FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant ON agent_workbench.sessions USING (owner_id = nullif(current_setting('app.owner_id',true),'')::uuid) WITH CHECK (owner_id = nullif(current_setting('app.owner_id',true),'')::uuid);
GRANT SELECT,INSERT,UPDATE ON agent_workbench.sessions TO scholar_runtime;
ALTER TABLE agent_workbench.nodes ADD CONSTRAINT nodes_root FOREIGN KEY(owner_id,project_id,root_id) REFERENCES agent_workbench.executions(owner_id,project_id,id);
ALTER TABLE agent_workbench.deliverables ADD CONSTRAINT deliverables_root FOREIGN KEY(owner_id,project_id,root_id) REFERENCES agent_workbench.executions(owner_id,project_id,id);
ALTER TABLE agent_workbench.calls ADD CONSTRAINT calls_root FOREIGN KEY(owner_id,project_id,root_id) REFERENCES agent_workbench.executions(owner_id,project_id,id);
ALTER TABLE agent_workbench.approvals ADD CONSTRAINT approvals_root FOREIGN KEY(owner_id,project_id,root_id) REFERENCES agent_workbench.executions(owner_id,project_id,id);
ALTER TABLE agent_workbench.executions ADD CONSTRAINT root_run FOREIGN KEY(owner_id,project_id,id) REFERENCES scholar.runs(owner_id,project_id,id);
ALTER TABLE agent_workbench.executions ADD CONSTRAINT root_session FOREIGN KEY(owner_id,project_id,session_id) REFERENCES agent_workbench.sessions(owner_id,project_id,id);
ALTER TABLE agent_workbench.executions ADD CONSTRAINT budgets_nonnegative CHECK(model_used>=0 AND tool_used>=0);
CREATE INDEX runnable_sessions ON agent_workbench.executions(session_id,created_at);
CREATE INDEX root_nodes ON agent_workbench.nodes(root_id,status);
CREATE INDEX active_memories ON agent_workbench.memories(owner_id,project_id,active);
ALTER TABLE agent_workbench.nodes ADD CONSTRAINT nodes_root_scope UNIQUE(owner_id,project_id,root_id,id);
ALTER TABLE agent_workbench.deliverables ADD CONSTRAINT deliverable_node FOREIGN KEY(owner_id,project_id,root_id,node_id) REFERENCES agent_workbench.nodes(owner_id,project_id,root_id,id);
ALTER TABLE agent_workbench.calls ADD CONSTRAINT call_node FOREIGN KEY(owner_id,project_id,root_id,node_id) REFERENCES agent_workbench.nodes(owner_id,project_id,root_id,id);
ALTER TABLE agent_workbench.approvals ADD CONSTRAINT approval_node FOREIGN KEY(owner_id,project_id,root_id,node_id) REFERENCES agent_workbench.nodes(owner_id,project_id,root_id,id);
ALTER TABLE agent_workbench.executions ADD CONSTRAINT root_predecessor FOREIGN KEY(owner_id,project_id,predecessor_id) REFERENCES agent_workbench.executions(owner_id,project_id,id);
ALTER TABLE agent_workbench.memories ADD CONSTRAINT previous_memory FOREIGN KEY(owner_id,project_id,previous_id) REFERENCES agent_workbench.memories(owner_id,project_id,id);
ALTER TABLE agent_workbench.executions ADD CONSTRAINT execution_state CHECK(state IN ('queued','running','waiting_children','waiting_review','waiting_input','needs_reconciliation','succeeded','partially_succeeded','failed','cancelled'));
ALTER TABLE agent_workbench.nodes ADD CONSTRAINT node_state CHECK(status IN ('pending','running','succeeded','failed','cancelled'));
ALTER TABLE agent_workbench.nodes ADD CONSTRAINT node_role CHECK(role IN ('supervisor','researcher','analyst','reviewer'));
ALTER TABLE agent_workbench.calls ADD CONSTRAINT call_state CHECK(status IN ('reserved','succeeded','unknown','failed','rejected'));
CREATE UNIQUE INDEX one_current_memory ON agent_workbench.memories(owner_id,project_id,subject) WHERE active;
CREATE FUNCTION agent_workbench.queue_available() RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
 PERFORM pg_advisory_xact_lock(hashtextextended('scholarship.agent.global-queue',0));
 RETURN (SELECT count(*)<100 FROM agent_workbench.executions WHERE state NOT IN ('succeeded','partially_succeeded','failed','cancelled'));
END $$;
REVOKE ALL ON FUNCTION agent_workbench.queue_available() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent_workbench.queue_available() TO scholar_runtime;
CREATE FUNCTION agent_workbench.expire_waits() RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE item record;
BEGIN
 FOR item IN SELECT a.id,a.root_id FROM agent_workbench.approvals a JOIN agent_workbench.executions e ON e.id=a.root_id WHERE a.status='pending' AND a.expires_at<now() AND e.state IN ('waiting_review','waiting_input','needs_reconciliation') FOR UPDATE OF a SKIP LOCKED LOOP
  UPDATE agent_workbench.approvals SET status='expired' WHERE id=item.id;
  UPDATE agent_workbench.executions SET state='partially_succeeded',error='{"reason":"human_wait_expired"}'::jsonb WHERE id=item.root_id;
  UPDATE scholar.runs SET status='partially_succeeded',finished_at=now() WHERE id=item.root_id AND status='waiting_user';
 END LOOP;
 -- Cancellation is authoritative even for queued or waiting workbench tasks.
 UPDATE agent_workbench.executions e SET state='cancelled' FROM scholar.runs r WHERE e.id=r.id AND r.status='cancelled' AND e.state NOT IN ('succeeded','partially_succeeded','failed','cancelled');
END $$;
REVOKE ALL ON FUNCTION agent_workbench.expire_waits() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent_workbench.expire_waits() TO scholar_runtime;
CREATE FUNCTION agent_workbench.immutable_asset() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF (to_jsonb(OLD)-'review') IS DISTINCT FROM (to_jsonb(NEW)-'review') THEN RAISE EXCEPTION 'research asset is immutable'; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER immutable_asset BEFORE UPDATE ON agent_workbench.deliverables FOR EACH ROW EXECUTE FUNCTION agent_workbench.immutable_asset();
