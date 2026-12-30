// herdr-web-client — structured API + live-event client (Spec §45, §52, §92).
//
// The web UI is a *client*: it consumes the same structured /api/v1 JSON and
// SSE event stream as the rest of the platform. No UI scraping of terminals,
// Docker, Slurm, or HTML. fetch/EventSource are injected so this is fully
// unit-testable with `node --test` (no browser required).

export class ApiError extends Error {
  constructor(status, body, message) {
    super(message || `HTTP ${status}`);
    this.status = status;
    this.body = body;
  }
}

const CONDITIONAL_ENTRIES = 64;

export class HerdrClient {
  constructor(baseUrl = '', { fetchImpl = fetch, user = 'operator', tenant = 'default', headers = {} } = {}) {
    this.base = baseUrl.replace(/\/+$/, '');
    this.fetch = fetchImpl;
    this.user = user;
    this.tenant = tenant;
    this.headers = { ...headers };  // extra headers (e.g. API key) sent on every request
    this.conditional = new Map();  // url -> { etag, text } (bounded by CONDITIONAL_ENTRIES)
  }

  get conditionalSize() { return this.conditional.size; }

  async getConditional(path, { signal } = {}) {
    const url = `${this.base}${path}`;
    const doFetch = this.fetch;
    for (let attempt = 0; attempt < 2; attempt++) {
      const held = attempt === 0 ? this.conditional.get(url) : undefined;
      const headers = { ...this.headers, Accept: 'application/json' };
      if (held) headers['If-None-Match'] = held.etag;
      const res = await doFetch(url, { method: 'GET', headers, signal });
      const current = () => this.conditional.get(url) === held;
      if (res.status === 304) {
        if (!held) continue;
        if (current()) { this.conditional.delete(url); this.conditional.set(url, held); }
        return { body: JSON.parse(held.text), notModified: true };
      }
      const text = await res.text();
      let json;
      try { json = text ? JSON.parse(text) : null; } catch { json = { raw: text }; }
      if (!res.ok) {
        throw new ApiError(res.status, json, (json && json.error) || `HTTP ${res.status}`);
      }
      const etag = res.headers?.get?.('ETag');
      if (!current()) return { body: json, notModified: false };
      this.conditional.delete(url);
      if (etag && text) {
        this.conditional.set(url, { etag, text });
        while (this.conditional.size > CONDITIONAL_ENTRIES) this.conditional.delete(this.conditional.keys().next().value);
      }
      return { body: json, notModified: false };
    }
    throw new ApiError(304, null, 'Not modified, but no remembered body');
  }

  async getJson(path, { signal } = {}) {
    return (await this.getConditional(path, { signal })).body;
  }

  async request(path, { method = 'GET', body, signal = AbortSignal.timeout(15000) } = {}) {
    const startedAt = Date.now();
    const url = `${this.base}${path}`;
    const headers = { ...this.headers, Accept: 'application/json', 'X-Herdr-User': this.user, 'X-Herdr-Tenant': this.tenant };
    let payload;
    if (body !== undefined) {
      headers['Content-Type'] = 'application/json';
      payload = JSON.stringify(body);
    }
    // Call fetch detached: the native Window.fetch throws "Illegal
    // invocation" if it is invoked as a method (receiver = this client),
    // so extract it to a local first (this === undefined).
    const doFetch = this.fetch;
    const res = await doFetch(url, { method, headers, body: payload, signal });
    const text = await res.text();
    let json;
    try {
      json = text ? JSON.parse(text) : null;
    } catch {
      json = { raw: text };
    }
    if (!res.ok) {
      const error = new ApiError(res.status, json,
        (json && json.error) || `HTTP ${res.status}`);
      error.requestId = res.headers?.get?.('X-Request-ID') || '';
      error.elapsedMs = Date.now() - startedAt;
      const retryAfter = res.headers?.get?.('Retry-After');
      if (retryAfter != null && retryAfter.trim() !== '') {
        const seconds = Number(retryAfter);
        const delay = Number.isFinite(seconds) ? seconds * 1000 : Date.parse(retryAfter) - Date.now();
        if (Number.isFinite(delay)) error.retryAfterMs = Math.max(0, delay);
      }
      throw error;
    }
    if (json && typeof json === 'object' && !Array.isArray(json)) {
      Object.defineProperty(json, '_requestMeta', {value: {
        requestId: res.headers?.get?.('X-Request-ID') || '',
        elapsedMs: Date.now() - startedAt,
      }, enumerable: false});
    }
    return json;
  }

  // Fleet config revision/drift status; null when the server has no fleet config (404).
  // Bounded (default 5 s) so a slow status endpoint cannot hold up the Hosts page.
  async getFleetConfigStatus({ signal, timeoutMs = 5000 } = {}) {
    const timeout = AbortSignal.timeout(timeoutMs);
    let bounded = timeout;
    if (signal && AbortSignal.any) bounded = AbortSignal.any([signal, timeout]);
    else if (signal) {   // older runtimes: honour the caller's signal too
      const ctl = new AbortController();
      for (const s of [signal, timeout]) {
        if (s.aborted) ctl.abort(s.reason); else s.addEventListener('abort', () => ctl.abort(s.reason), { once: true });
      }
      bounded = ctl.signal;
    }
    try {
      return await this.request('/api/v1/fleet/config/status', { signal: bounded });
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) return null;
      throw err;
    }
  }

  // Memory Explorer (read-only): the control plane authorizes and proxies herdr-memory; the browser holds no memory credentials.
  exploreMemory(params, { signal } = {}) {
    return this.request(`/api/v1/memory/search?${params}`, { signal });
  }

  getMemoryRecord(id, { signal, kind, scope, project } = {}) {
    const params = new URLSearchParams();
    for (const [key, value] of Object.entries({ kind, scope, project })) {
      if (value != null && value !== '') params.set(key, value);
    }
    const query = params.toString();
    // A caller's close/replace signal must not remove request()'s 15 s bound.
    let bounded = signal;
    if (signal) {
      const deadline = AbortSignal.timeout(15000);
      if (AbortSignal.any) bounded = AbortSignal.any([signal, deadline]);
      else {
        const controller = new AbortController();
        for (const source of [signal, deadline]) {
          if (source.aborted) controller.abort(source.reason);
          else source.addEventListener('abort', () => controller.abort(source.reason), { once: true });
        }
        bounded = controller.signal;
      }
    }
    return this.request(`/api/v1/memory/${encodeURIComponent(id)}${query ? `?${query}` : ''}`, { signal: bounded });
  }

  getMemoryServiceStatus({ signal } = {}) {
    return this.request('/api/v1/memory/status', { signal });
  }

  getHandoffTree({ signal, sessionId } = {}) {
    return this.request(`/api/v1/handoffs/tree${sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : ''}`, { signal });
  }

  getHandoffOverview({ signal } = {}) {
    return this.request('/api/v1/handoffs/overview', { signal });
  }

  pageHandoffs({ state, workspace, attention, cursor, limit = 50, signal } = {}) {
    const query = new URLSearchParams({ limit: String(limit) });
    if (state) query.set('state', state);
    if (workspace) query.set('workspace', workspace);
    if (attention) query.set('attention', '1');
    if (cursor) query.set('cursor', cursor);
    return this.request(`/api/v1/handoffs?${query}`, { signal });
  }

  getHandoff(id, { signal } = {}) {
    return this.request(`/api/v1/handoffs/${encodeURIComponent(id)}`, { signal });
  }

  getHandoffChain(id, { signal } = {}) {
    return this.request(`/api/v1/handoffs/${encodeURIComponent(id)}/chain`, { signal });
  }

  listHandoffs(state, { signal } = {}) {
    const query = state ? `?state=${encodeURIComponent(state)}` : '';
    return this.request(`/api/v1/handoffs${query}`, { signal });
  }

  listArtifacts({ q, type, status, offset, limit, signal } = {}) {
    const query = new URLSearchParams();
    for (const [key, value] of Object.entries({ q, type, status, offset, limit })) {
      if (value != null && value !== '') query.set(key, String(value));
    }
    return this.request(`/api/v1/artifacts${query.size ? `?${query}` : ''}`, { signal });
  }

  // The dashboard artifact library: the artifact host's feed and folders, read-only.
  listLibrary({ q, sources, folderId, type, since, until, offset, limit, signal } = {}) {
    const query = new URLSearchParams();
    const wanted = { q, sources: Array.isArray(sources) ? sources.join(',') : sources, folder_id: folderId, type, since, until, offset, limit };
    for (const [key, value] of Object.entries(wanted)) {
      if (value != null && value !== '') query.set(key, String(value));
    }
    return this.request(`/api/v1/library${query.size ? `?${query}` : ''}`, { signal });
  }

  // Read-only: the library has no write call (approve, revoke, file and delete stay on the member page).
  libraryItem(artifactId, { signal } = {}) {
    return this.request(`/api/v1/library/items/${encodeURIComponent(artifactId)}`, { signal });
  }

  libraryVersions(artifactId, { signal } = {}) {
    return this.request(`/api/v1/library/items/${encodeURIComponent(artifactId)}/versions`, { signal });
  }

  libraryShares(artifactId, { signal } = {}) {
    return this.request(`/api/v1/library/shares?artifact_id=${encodeURIComponent(artifactId)}`, { signal });
  }

  /** The dashboard-origin URL of one content file (the server proxies the host; the host key never reaches the browser). */
  libraryContentUrl(itemId, versionId, path) {
    const pieces = String(path).split('/').map(encodeURIComponent).join('/');
    return `${this.base}/api/v1/library/content/${encodeURIComponent(itemId)}/${encodeURIComponent(versionId)}/${pieces}`;
  }

  // Owner-only delete (tombstone / purge now) and restore. The server answers a non-owner with a plain 404.
  artifactDeleteAccess({ signal } = {}) {
    return this.request('/api/v1/artifacts/delete-access', { signal });
  }

  listTombstonedArtifacts({ signal } = {}) {
    return this.request('/api/v1/artifacts/tombstoned', { signal });
  }

  // A permanent delete must carry the typed count as a string: it is refused here, before any request, if it does not.
  async deleteArtifacts(ids, { mode = 'tombstone', reason, holdDays, confirm, requestKey, signal } = {}) {
    if (!Array.isArray(ids) || !ids.length) throw new Error('Select at least one artifact');
    if (ids.length > 200) throw new Error('At most 200 artifacts per request');
    if (mode === 'purge_now' && confirm !== String(new Set(ids).size)) throw new Error('A permanent delete needs its typed confirm count');
    const body = { ids, mode, reason };
    if (holdDays !== undefined) body.hold_days = holdDays;
    if (mode === 'purge_now') body.confirm = confirm;
    if (requestKey) body.request_key = requestKey;
    return this.request('/api/v1/artifacts/delete', { method: 'POST', body, signal });
  }

  async restoreArtifacts(ids, { requestKey, signal } = {}) {
    if (!Array.isArray(ids) || !ids.length) throw new Error('Select at least one artifact');
    if (ids.length > 200) throw new Error('At most 200 artifacts per request');
    return this.request('/api/v1/artifacts/restore', { method: 'POST', body: requestKey ? { ids, request_key: requestKey } : { ids }, signal });
  }

  // Artifacts bound to a project, issue, task or room (P03). The server filters by what the caller may read.
  artifactsForContext(kind, ref, { q, mediaType, limit, cursor, signal } = {}) {
    const query = new URLSearchParams();
    for (const [key, value] of Object.entries({ q, media_type: mediaType, limit, cursor })) {
      if (value != null && value !== '') query.set(key, String(value));
    }
    return this.request(`/api/v1/artifacts/for/${encodeURIComponent(kind)}/${encodeURIComponent(ref)}${query.size ? `?${query}` : ''}`, { signal });
  }

  artifactLinks(id, { signal } = {}) {
    return this.request(`/api/v1/artifacts/${encodeURIComponent(id)}/links`, { signal });
  }

  // The persistent Work Graph (unified workspace P02/P06). 404 while control_plane.unified_workspace is off.
  workGraphSnapshot(root, { depth = 2, maxNodes = 200, asOf, signal } = {}) {
    const query = new URLSearchParams({ root, depth: String(depth), max_nodes: String(maxNodes) });
    if (asOf) query.set('as_of', asOf);
    return this.request(`/api/v1/graph/work/snapshot?${query}`, { signal });
  }

  workGraphLayout(ref, { which = 'effective', signal } = {}) {
    return this.request(`/api/v1/graph/work/layout?${new URLSearchParams({ ref, which })}`, { signal });
  }

  saveWorkGraphLayout(ref, document, { shared = false, ifMatch, signal } = {}) {
    return this.request('/api/v1/graph/work/layout', {
      method: 'PUT', body: { ref, document, shared, ...(ifMatch ? { if_match: ifMatch } : {}) }, signal,
    });
  }

  // The teams the caller may see (explicit teams plus each project's own). status: active (default), archived or all.
  workGraphTeams({ status, limit, cursor, signal } = {}) {
    const query = new URLSearchParams();
    if (status) query.set('status', status);
    if (limit) query.set('limit', String(limit));
    if (cursor) query.set('cursor', cursor);
    const qs = query.toString();
    return this.request(`/api/v1/graph/work/teams${qs ? `?${qs}` : ''}`, { signal });
  }

  getArtifact(id, { signal } = {}) {
    return this.request(`/api/v1/artifacts/${encodeURIComponent(id)}`, { signal });
  }

  artifactDownloadUrl(id) {
    return `${this.base}/api/v1/artifacts/${encodeURIComponent(id)}/download`;
  }

  // Static (sanitised) copy of the current file: { kind, html, too_large }.
  artifactRender(id, { signal } = {}) {
    return this.request(`/api/v1/artifacts/${encodeURIComponent(id)}/render`, { signal });
  }

  // Static copy of one legacy report output of a version.
  artifactOutputRender(id, versionId, index, { signal } = {}) {
    return this.request(`${this.artifactReportPath(id, versionId)}/outputs/${encodeURIComponent(index)}/render`, { signal });
  }

  // Static copy of a report version's lightweight preview.
  artifactReportPreviewRender(id, versionId, { signal } = {}) {
    return this.request(`${this.artifactReportPath(id, versionId)}/preview/render`, { signal });
  }

  // A report version's HTML asset, served under a no-script sandbox CSP: the only URL the dashboard frames.
  artifactRichUrl(id, versionId) {
    return `${this.base}${this.artifactReportPath(id, versionId)}/rich`;
  }

  // The sandboxed raw view, opened in a new tab (never framed).
  artifactLiveUrl(id) {
    return `${this.base}/api/v1/artifacts/${encodeURIComponent(id)}/live`;
  }

  // The current file's bytes (the /download route, with this client's headers).
  artifactBytes(id, { signal } = {}) {
    return this.artifactReportContent(`/api/v1/artifacts/${encodeURIComponent(id)}/download`, 'buffer', signal);
  }

  artifactVersions(id, { signal, summary = false } = {}) {
    return this.request(`/api/v1/artifacts/${encodeURIComponent(id)}/versions${summary ? '?summary=true' : ''}`, { signal });
  }

  artifactVersion(id, versionId, { signal } = {}) {
    return this.request(`/api/v1/artifacts/${encodeURIComponent(id)}/versions/${encodeURIComponent(versionId)}`, { signal });
  }

  artifactSharesPath(id, shareId) {
    const base = `/api/v1/artifacts/${encodeURIComponent(id)}/shares`;
    return shareId === undefined ? base : `${base}/${encodeURIComponent(shareId)}`;
  }

  listArtifactShares(id, { signal } = {}) {
    return this.request(this.artifactSharesPath(id), { signal });
  }

  createArtifactShare(id, body, { signal } = {}) {
    return this.request(this.artifactSharesPath(id), { method: 'POST', body, signal });
  }

  getArtifactShare(id, shareId, { signal } = {}) {
    return this.request(this.artifactSharesPath(id, shareId), { signal });
  }

  approveArtifactShare(id, shareId, { signal } = {}) {
    return this.request(`${this.artifactSharesPath(id, shareId)}/approve`, { method: 'POST', body: { confirm: true }, signal });
  }

  revokeArtifactShare(id, shareId, { signal } = {}) {
    return this.request(`${this.artifactSharesPath(id, shareId)}/revoke`, { method: 'POST', body: {}, signal });
  }

  artifactShareEvents(id, shareId, { signal } = {}) {
    return this.request(`${this.artifactSharesPath(id, shareId)}/events`, { signal });
  }

  // Operator Access page (/api/v1/access): who may come in through which door, and the operator's decisions.
  access({ signal } = {}) {
    return this.request('/api/v1/access', { signal });
  }

  accessPerson(uid, { signal } = {}) {
    return this.request(`/api/v1/access/people/${encodeURIComponent(uid)}`, { signal });
  }

  /** `action` is approve, deny, disable, enable or revoke. */
  accessDecide(uid, action, reason, { signal } = {}) {
    return this.request(`/api/v1/access/people/${encodeURIComponent(uid)}/${encodeURIComponent(action)}`,
      { method: 'POST', body: reason ? { reason } : {}, signal });
  }

  // Operator controls for member-owned artifacts (/api/v1/artifact-members); a viewer key answers 403.
  artifactMemberPath(member, ...rest) {
    return ['/api/v1/artifact-members', encodeURIComponent(member), ...rest.map(encodeURIComponent)].join('/');
  }

  listArtifactMembers({ signal } = {}) {
    return this.request('/api/v1/artifact-members', { signal });
  }

  getArtifactMember(member, { signal } = {}) {
    return this.request(this.artifactMemberPath(member), { signal });
  }

  listArtifactMemberLinks({ audience, state, signal } = {}) {
    const query = new URLSearchParams();
    if (audience) query.set('audience', audience);
    if (state) query.set('state', state);
    const text = query.toString();
    return this.request(`/api/v1/artifact-members/links${text ? `?${text}` : ''}`, { signal });
  }

  /** `limits` holds any of max_artifact_bytes / max_member_bytes / max_artifacts; null clears an override. */
  setArtifactMemberLimits(member, limits, { signal } = {}) {
    return this.request(this.artifactMemberPath(member, 'limits'), { method: 'POST', body: limits, signal });
  }

  setArtifactMemberSharing(member, enabled, { signal } = {}) {
    return this.request(this.artifactMemberPath(member, 'sharing'), { method: 'POST', body: { enabled }, signal });
  }

  revokeArtifactMemberShare(member, shareId, { signal } = {}) {
    return this.request(this.artifactMemberPath(member, 'shares', shareId, 'revoke'), { method: 'POST', body: {}, signal });
  }

  /** Permanent: `confirm` must repeat the artifact id exactly. */
  purgeArtifactMemberArtifact(member, artifactId, confirm, { signal } = {}) {
    return this.request(this.artifactMemberPath(member, 'artifacts', artifactId, 'purge'), { method: 'POST', body: { confirm }, signal });
  }

  /** Annotations on an artifact's shares (owner view): one page, newest first; pass the returned `next` as `before`. */
  listArtifactAnnotations(id, { status = 'open', limit, before, signal } = {}) {
    const query = new URLSearchParams({ status });
    if (limit !== undefined && limit !== null) query.set('limit', String(limit));
    if (before !== undefined && before !== null) query.set('before', before);
    return this.request(`/api/v1/artifacts/${encodeURIComponent(id)}/annotations?${query}`, { signal });
  }

  dismissArtifactAnnotation(id, annotationId, { signal } = {}) {
    return this.request(`/api/v1/artifacts/${encodeURIComponent(id)}/annotations/${encodeURIComponent(annotationId)}/dismiss`,
      { method: 'POST', body: {}, signal });
  }

  // Artifact collaborators (owner view): grants for agents, one-time invite grants, activity, version diffs.
  artifactCollabPath(id, tail = '') {
    return `/api/v1/artifacts/${encodeURIComponent(id)}${tail}`;
  }

  listArtifactCollaborators(id, { signal } = {}) {
    return this.request(this.artifactCollabPath(id, '/collaborators'), { signal });
  }

  grantArtifactCollaborator(id, body, { signal } = {}) {
    return this.request(this.artifactCollabPath(id, '/collaborators'), { method: 'POST', body, signal });
  }

  revokeArtifactCollaborator(id, agentId, { signal } = {}) {
    return this.request(this.artifactCollabPath(id, `/collaborators/${encodeURIComponent(agentId)}/revoke`), { method: 'POST', body: {}, signal });
  }

  grantArtifactInvite(id, body, { signal } = {}) {
    return this.request(this.artifactCollabPath(id, '/collaborators/invite-grant'), { method: 'POST', body, signal });
  }

  artifactCollabActivity(id, { signal } = {}) {
    return this.request(this.artifactCollabPath(id, '/collab-activity'), { signal });
  }

  artifactVersionDiff(id, versionId, { signal } = {}) {
    return this.request(this.artifactCollabPath(id, `/versions/${encodeURIComponent(versionId)}/diff`), { signal });
  }

  restrictArtifactCollab(id, { signal } = {}) {
    return this.request(this.artifactCollabPath(id, '/collab-restrict'), { method: 'POST', body: {}, signal });
  }

  async restoreArtifactVersion(id, versionId, { signal } = {}) {
    const unsupported = () => Object.assign(new Error('Restore is not supported for report artifacts'), { code: 'restore_unsupported' });
    const artifact = await this.getArtifact(id, { signal });
    if (artifact.artifact_type === 'report') throw unsupported();
    const version = await this.artifactVersion(id, versionId, { signal });
    if (version.report_descriptor) throw unsupported();
    const head = artifact.current_version_id;
    if (!head) throw Object.assign(new Error('Artifact has no head version to restore onto'), { code: 'restore_no_head' });
    return this.request(`/api/v1/artifacts/${encodeURIComponent(id)}/versions`, {
      method: 'POST', signal,
      body: {
        base_version_id: head,
        source_manifest_blob: version.source_manifest_blob,
        output_manifest: version.output_manifest,
        provenance: { restored_from: versionId },
        idempotency_key: `restore-${versionId}-${head}`,
      },
    });
  }

  artifactReviews(id, { signal } = {}) {
    return this.request(`/api/v1/artifacts/${encodeURIComponent(id)}/reviews`, { signal });
  }

  requestArtifactReview(artifactId, versionId, { signal } = {}) {
    return this.request('/api/v1/artifact-reviews', {
      method: 'POST', body: { artifact_id: artifactId, version_id: versionId }, signal,
    });
  }

  completeArtifactReview(reviewId, decision, comments = [], { signal } = {}) {
    return this.request(`/api/v1/artifact-reviews/${encodeURIComponent(reviewId)}/complete`, {
      method: 'POST', body: { decision, comments }, signal,
    });
  }

  artifactReport(id, versionId, { signal } = {}) {
    return this.request(`${this.artifactReportPath(id, versionId)}/report`, { signal });
  }

  artifactReportPath(id, versionId) {
    return `/api/v1/artifacts/${encodeURIComponent(id)}/versions/${encodeURIComponent(versionId)}`;
  }

  artifactReportDiff(id, versionId, baseVersionId, { signal } = {}) {
    return this.request(`${this.artifactReportPath(id, versionId)}/diff?base_version_id=${encodeURIComponent(baseVersionId)}`, { signal });
  }

  artifactReportFeedback(id, versionId, { signal, limit, offset } = {}) {
    const query = new URLSearchParams();
    if (limit != null) query.set('limit', String(limit));
    if (offset != null) query.set('offset', String(offset));
    return this.request(`${this.artifactReportPath(id, versionId)}/feedback${query.size ? `?${query}` : ''}`, { signal });
  }

  addArtifactReportFeedback(id, versionId, body, { signal } = {}) {
    return this.request(`${this.artifactReportPath(id, versionId)}/feedback`, { method: 'POST', body, signal });
  }

  recordArtifactReportCheck(id, versionId, body, { signal } = {}) {
    return this.request(`${this.artifactReportPath(id, versionId)}/checks`, { method: 'POST', body, signal });
  }

  artifactReportAssetUrl(id, versionId, assetId) {
    return `${this.base}${this.artifactReportPath(id, versionId)}/assets/${encodeURIComponent(assetId)}`;
  }

  artifactReportPreview(id, versionId, { signal } = {}) {
    return this.artifactReportContent(`${this.artifactReportPath(id, versionId)}/preview`, 'text', signal);
  }

  downloadArtifactReportAsset(id, versionId, assetId, { signal } = {}) {
    return this.artifactReportContent(`${this.artifactReportPath(id, versionId)}/assets/${encodeURIComponent(assetId)}`, 'blob', signal);
  }

  async artifactReportContent(path, kind, signal) {
    const doFetch = this.fetch;
    const response = await doFetch(`${this.base}${path}`, {
      headers: { ...this.headers, 'X-Herdr-User': this.user, 'X-Herdr-Tenant': this.tenant, Accept: kind === 'text' ? 'text/html' : 'application/octet-stream' }, signal,
    });
    if (!response.ok) {
      const text = await response.text();
      let body;
      try { body = JSON.parse(text); } catch { body = { raw: text }; }
      const error = new ApiError(response.status, body, body?.error || `HTTP ${response.status}`);
      error.requestId = response.headers?.get?.('X-Request-ID') || '';
      throw error;
    }
    return kind === 'text' ? response.text() : kind === 'buffer' ? response.arrayBuffer() : response.blob();
  }

  listPublications({ signal } = {}) {
    return this.request('/api/v1/publications', { signal });
  }

  approvePublication(id, { signal } = {}) {
    return this.request(`/api/v1/publications/${encodeURIComponent(id)}/approve`, {
      method: 'POST', body: {}, signal,
    });
  }

  revokePublication(id, { signal } = {}) {
    return this.request(`/api/v1/publications/${encodeURIComponent(id)}/revoke`, {
      method: 'POST', body: {}, signal,
    });
  }

  schedulerCapacity(body, { signal } = {}) {
    return this.request('/api/v1/scheduler/capacity', body ? { method: 'POST', body, signal } : { signal });
  }

  schedulerCapacityReport({ signal } = {}) {
    return this.request('/api/v1/scheduler/capacity/report', { signal });
  }

  schedulerOverview({ signal } = {}) {
    return this.request('/api/v1/scheduler', { signal });
  }

  schedulerPlan(request, { signal } = {}) {
    return this.request('/api/v1/scheduler/plan', { method: 'POST', body: request, signal });
  }

  schedulerSetHostPolicy(request, { signal } = {}) {
    return this.request('/api/v1/scheduler/host-policy', { method: 'POST', body: request, signal });
  }

  // -- missions -----------------------------------------------------------
  listMissions(status, { signal } = {}) {
    const q = status ? `?status=${encodeURIComponent(status)}` : '';
    return this.request(`/api/v1/missions${q}`, { signal });
  }

  getMission(id) {
    return this.request(`/api/v1/missions/${encodeURIComponent(id)}`);
  }

  missionTests(id, { signal } = {}) {
    return this.request(`/api/v1/missions/${encodeURIComponent(id)}/tests`, { signal });
  }

  missionBuilds(id, { signal } = {}) {
    return this.request(`/api/v1/missions/${encodeURIComponent(id)}/builds`, { signal });
  }

  missionReviews(id, { signal } = {}) {
    return this.request(`/api/v1/missions/${encodeURIComponent(id)}/reviews`, { signal });
  }

  missionPulls(id, { signal } = {}) {
    return this.request(`/api/v1/missions/${encodeURIComponent(id)}/pulls`, { signal });
  }

  listMissionActivity({ signal } = {}) {
    return this.request('/api/v1/mission-activity', { signal });
  }

  missionActivity(id, { signal } = {}) {
    return this.request(`/api/v1/missions/${encodeURIComponent(id)}/activity`, { signal });
  }

  missionTimeline(id) {
    return this.request(`/api/v1/missions/${encodeURIComponent(id)}/timeline`);
  }

  // -- sessions -----------------------------------------------------------
  listSessions(status, { signal } = {}) {
    const q = status ? `?status=${encodeURIComponent(status)}` : '';
    return this.request(`/api/v1/sessions${q}`, { signal });
  }

  getSession(id, { signal } = {}) {
    return this.request(`/api/v1/sessions/${encodeURIComponent(id)}`, { signal });
  }

  // Commits and pull requests the server can attribute to this agent without guessing (state: linked | ambiguous | none).
  getSessionCommits(id, { signal } = {}) {
    return this.request(`/api/v1/sessions/${encodeURIComponent(id)}/commits`, { signal });
  }

  getAgentSummary(id, { signal } = {}) {
    return this.request(`/api/v1/sessions/${encodeURIComponent(id)}/summary`, { signal });
  }

  regenerateAgentSummary(id) {
    return this.request(`/api/v1/sessions/${encodeURIComponent(id)}/summary`, { method: 'POST', body: {} });
  }

  // Hand one stored blocker/next step back to the agent that owns the summary.
  // The server re-checks `text` against the stored item and dedupes replays.
  fixSummaryItem(id, list, index, text) {
    return this.request(`/api/v1/sessions/${encodeURIComponent(id)}/summary/fix`, {
      method: 'POST', body: { list, index, text },
    });
  }

  // Start the full /summary report for one session; the result arrives as `full_report` on getAgentSummary.
  startSummaryReport(id) {
    return this.request(`/api/v1/sessions/${encodeURIComponent(id)}/summary/report`, { method: 'POST', body: {} });
  }

  // Terminal button: the server builds the attach command from the session record; the
  // viewer runs it in their own terminal. Nothing is sent but the session id.
  getTerminalAttach(id) {
    return this.request(`/api/v1/sessions/${encodeURIComponent(id)}/terminal`, { method: 'POST', body: {} });
  }

  renameAgent(id, name, expectedVersion) {
    return this.request(`/api/v1/sessions/${encodeURIComponent(id)}/name`, {
      method: 'POST', body: { name, expected_version: expectedVersion },
    });
  }

  // -- services / hosts ---------------------------------------------------
  /**
   * Services arrive in capped pages (`pagination.next_offset`). By default the
   * remaining pages are fetched one request at a time and merged, so callers
   * still receive the whole inventory; pass `all:false` for the first page only.
   */
  listServices({ signal, all = true } = {}) {
    return this._collectPages('/api/v1/services', 'services', { signal, all, limit: 1000,
      identity: (row) => row?.service_id });
  }

  /**
   * Follow `pagination.next_offset` and merge pages, requesting the largest page
   * the server allows. The server keeps no snapshot between requests, so rows can
   * shift and repeat across pages: they are de-duplicated by `identity`. A cursor
   * that does not advance (or too many pages) stops the loop and is reported as
   * `pagination.truncated` with `pagination.error` instead of duplicating rows.
   */
  async _collectPages(path, field, { signal, all, limit, identity }) {
    const page = (offset) => this.request(
      `${path}?limit=${limit}${offset ? `&offset=${encodeURIComponent(offset)}` : ''}`, { signal });
    const first = await page(0);
    let next = first?.pagination?.next_offset;
    if (!all || next == null) return first;
    const rows = [], seen = new Set();
    const add = (list) => {
      for (const row of list || []) {
        const id = identity(row);
        if (id != null) { if (seen.has(id)) continue; seen.add(id); }
        rows.push(row);
      }
    };
    add(first[field]);
    let offset = 0, error = null;
    for (let pages = 1; next != null; pages++) {
      if (!Number.isInteger(next) || next <= offset) { error = 'pagination cursor did not advance'; break; }
      if (pages >= 200) { error = 'pagination page cap reached'; break; }
      offset = next;
      const body = await page(offset);
      add(body?.[field]);
      next = body?.pagination?.next_offset;
    }
    const truncated = next != null || error != null;
    return { ...first, [field]: rows,
      pagination: { ...first.pagination, limit: rows.length, next_offset: error ? next ?? null : null,
        truncated, ...(error ? { error } : {}) } };
  }

  listServiceCatalog({scope='herdr', status='current', includeArchived=false,
    search='', hostId='', groupBy='project', limit=100, cursor, signal} = {}) {
    const query = new URLSearchParams({view:'catalog', scope:scope==='local'?'unassigned':scope,
      status, include_archived:String(includeArchived), search, host_id:hostId,
      group_by:groupBy, limit:String(limit)});
    if(cursor != null)query.set('cursor',cursor);
    return this.request(`/api/v1/services?${query}`, {signal});
  }

  getService(serviceId, {signal} = {}) {
    return this.request(`/api/v1/services/${encodeURIComponent(serviceId)}`, {signal});
  }

  /** Canonical fabric URLs for URLs in agent output (read-only; originals are never changed). */
  resolveFabricUrls(urls, sourceMachine = null, { signal } = {}) {
    return this.request('/api/v1/fabric/resolve-urls', { method: 'POST', body: { urls, source_machine: sourceMachine }, signal });
  }

  /** Names that mark a URL as the fabric's (public fleet name, legacy aliases). */
  getFabricNames({ signal } = {}) {
    return this.request('/api/v1/fabric/names', { signal });
  }

  listFabricServices({ signal } = {}) {
    return this.request('/api/v1/fabric/services', { signal });
  }

  listAiSync({ signal } = {}) {
    return this.request('/api/v1/ai-sync', { signal });
  }

  listHosts({ signal } = {}) {
    return this.request('/api/v1/hosts', { signal });
  }

  // -- activity / analytics ------------------------------------------------
  activity(limit = 50, { signal } = {}) {
    return this.request(`/api/v1/activity?limit=${limit}`, { signal });
  }

  /** LLM page statistics. `params` are the query filters (window, group, project, model, ...). */
  llm(what, params = {}) {
    const q = new URLSearchParams(Object.entries(params).filter(([, v]) => v != null && v !== ''));
    return this.request(`/api/v1/llm/${encodeURIComponent(what)}${q.size ? `?${q}` : ''}`);
  }

  /** Stored outcome summaries keyed by mission key, for the mission catalog rows. */
  missionOutcomes({ signal } = {}) {
    return this.request('/api/v1/mission-outcomes', { signal });
  }

  /** G1: deduped started/finished/paused_quota lifecycle events in the half-open window [since, until) (needs work_center_v1). */
  weeklyEvents({ since, until, limit, after, signal } = {}) {
    const query = new URLSearchParams({ since, until });
    if (limit !== undefined) query.set('limit', String(limit));
    if (after !== undefined) query.set('after', after);
    return this.request(`/api/v1/work/weekly-events?${query}`, { signal });
  }

  /** One mission's story (header, needs, events, agents, outcome, usage). Rejects with status 404 when unknown. */
  missionStory(key, { signal } = {}) {
    return this.request(`/api/v1/missions/${encodeURIComponent(key)}/story`, { signal });
  }

  /** Neighbours of one entity (cross-linking). Rejects with status 404 for an unknown entity. */
  related(kind, id, { signal } = {}) {
    const q = new URLSearchParams({ kind, id });
    return this.request(`/api/v1/related?${q}`, { signal });
  }

  /** Fleet attention inbox (derived server-side; ack/snooze are shared by every browser). */
  attention(params = {}, { signal } = {}) {
    const q = new URLSearchParams(Object.entries(params).filter(([, v]) => v != null && v !== ''));
    return this.request(`/api/v1/attention${q.size ? `?${q}` : ''}`, { signal });
  }

  attentionAct(action, body) {
    if (!['ack', 'snooze', 'clear'].includes(action)) throw new Error(`unknown attention action: ${action}`);
    return this.request(`/api/v1/attention/${action}`, { method: 'POST', body });
  }

  analytics(kind = 'sessions') {
    return this.request(`/api/v1/analytics/${encodeURIComponent(kind)}`);
  }

  // -- interaction ----------------------------------------------------------
  sendMessage(sessionId, message, artifactIds = [], operationId) {
    return this.request(
      `/api/v1/sessions/${encodeURIComponent(sessionId)}/messages`,
      { method: 'POST', body: { message, artifact_ids: artifactIds, ...(operationId ? {operation_id: operationId} : {}) } });
  }

  sessionAction(sessionId, action) {
    return this.request(
      `/api/v1/sessions/${encodeURIComponent(sessionId)}/actions`,
      { method: 'POST', body: { action } });
  }

  listCollabAgentLinks() {
    return this.request('/api/v1/collab/fleet/agent-links');
  }

  // -- agent inspector (spec 0200) -----------------------------------------
  getInspector(sessionId, { view = 'all', q, agentId, since_rev, limit, before_seq } = {}) {
    const p = new URLSearchParams({ view });
    if (q) p.set('q', q);
    if (agentId) p.set('agent_id', agentId);
    if (since_rev) p.set('since_rev', String(since_rev));
    if (limit) p.set('limit', String(limit));
    if (before_seq != null) p.set('before_seq', String(before_seq));
    return this.request(
      `/api/v1/sessions/${encodeURIComponent(sessionId)}/inspector?${p}`);
  }

  // Events older than the in-memory ring, one page from Postgres; pass the previous `next_cursor` as `before`.
  getInspectorHistory(sessionId, { view = 'all', limit, before } = {}) {
    const p = new URLSearchParams({ view });
    if (limit) p.set('limit', String(limit));
    if (before) p.set('before', before);
    return this.request(
      `/api/v1/sessions/${encodeURIComponent(sessionId)}/inspector/history?${p}`);
  }

  getInspectorEvent(sessionId, seq) {
    return this.request(
      `/api/v1/sessions/${encodeURIComponent(sessionId)}/inspector/events/${seq}`);
  }

  getInspectorPrefs(sessionId) {
    return this.request(sessionId
      ? `/api/v1/sessions/${encodeURIComponent(sessionId)}/inspector/preferences`
      : '/api/v1/inspector/preferences');
  }

  setInspectorPrefs(sessionId, prefs) {
    return this.request(sessionId
      ? `/api/v1/sessions/${encodeURIComponent(sessionId)}/inspector/preferences`
      : '/api/v1/inspector/preferences', { method: 'POST', body: prefs });
  }

  inspectorStreamUrl(sessionId) {
    return `${this.base}/api/v1/sessions/${encodeURIComponent(sessionId)}/inspector/stream`;
  }

  // -- GitHub project and issue inventory ---------------------------------
  getGithub({ page, per_page, search, signal } = {}) {
    const query = new URLSearchParams();
    for (const [key, value] of Object.entries({ page, per_page, search })) {
      if (value != null) query.set(key, String(value));
    }
    return this.request(`/api/v1/github${query.size ? `?${query}` : ''}`, { signal });
  }

  // One GitHub list read as { body, notModified }. `since` (a revision the caller holds) asks for a
  // delta: { revision, resync:false, upserted, removed }, or { resync:true, <full list> }.
  getGithubConditional(kind, { repository, tab, search, page, per_page, since, signal } = {}) {
    const query = new URLSearchParams();
    const params = kind === 'issues' ? { repository, tab, search, page, per_page, since } : { page, per_page, search, since };
    for (const [key, value] of Object.entries(params)) {
      if (value != null && !(key === 'repository' && value === '')) query.set(key, String(value));
    }
    const path = kind === 'issues' ? '/api/v1/github/issues' : '/api/v1/github';
    return this.getConditional(`${path}${query.size ? `?${query}` : ''}`, { signal });
  }

  // GitHub Projects v2 (read-only): the in-scope projects, or one project's items with `project`.
  // Same contract as getGithubConditional: { body, notModified }, `since` asks for a delta.
  getGithubProjects({ project, since, signal } = {}) {
    const query = new URLSearchParams();
    if (project) query.set('project', String(project));
    if (since != null) query.set('since', String(since));
    return this.getConditional(`/api/v1/github/projects${query.size ? `?${query}` : ''}`, { signal });
  }

  getGithubIssues(repository, { tab, search, page, per_page, signal } = {}) {
    const query = new URLSearchParams();
    for (const [key, value] of Object.entries({ repository, tab, search, page, per_page })) {
      if (value != null && !(key === 'repository' && value === '')) query.set(key, String(value));
    }
    return this.request(`/api/v1/github/issues${query.size ? `?${query}` : ''}`, { signal });
  }

  getGithubIssue(repository, number, { signal } = {}) {
    const query = new URLSearchParams({ repository, number: String(number) });
    return this.request(`/api/v1/github/issue?${query}`, { signal });
  }

  // -- architecture explorer (immutable commit-keyed snapshots) ----------------
  _arch(path, params = {}, signal) {
    const q = new URLSearchParams();
    for (const [k, v] of Object.entries(params)) if (v != null && v !== '') q.set(k, String(v));
    return this.request(`/api/v1/architecture/${path}${q.size ? `?${q}` : ''}`, { signal });
  }
  listArchitectureSnapshots({ signal, ...params } = {}) { return this._arch('snapshots', params, signal); }
  listArchitectureAnalyses({ signal, ...params } = {}) { return this._arch('analyses', params, signal); }
  getArchitectureChildren(sid, { signal, ...params } = {}) { return this._arch(`snapshots/${encodeURIComponent(sid)}/children`, params, signal); }
  searchArchitectureNodes(sid, { signal, ...params } = {}) { return this._arch(`snapshots/${encodeURIComponent(sid)}/nodes`, params, signal); }
  getArchitectureNode(sid, nid, { signal } = {}) { return this._arch(`snapshots/${encodeURIComponent(sid)}/nodes/${encodeURIComponent(nid)}`, {}, signal); }
  expandArchitectureNode(sid, nid, { signal, ...params } = {}) { return this._arch(`snapshots/${encodeURIComponent(sid)}/nodes/${encodeURIComponent(nid)}/edges`, params, signal); }
  diffArchitecture(base, head, { signal, ...params } = {}) { return this._arch('diff', { base, head, ...params }, signal); }
  getArchitectureBase(sid, { signal } = {}) { return this._arch(`snapshots/${encodeURIComponent(sid)}/base`, {}, signal); }
  getArchitectureOverlays(sid, { signal } = {}) { return this._arch(`snapshots/${encodeURIComponent(sid)}/overlays`, {}, signal); }
  getArchitectureCorrelations(sid, { signal, ...params } = {}) { return this._arch(`snapshots/${encodeURIComponent(sid)}/correlations`, params, signal); }
  getArchitectureNodeRooms(sid, nid, { signal } = {}) { return this._arch(`snapshots/${encodeURIComponent(sid)}/nodes/${encodeURIComponent(nid)}/rooms`, {}, signal); }
  getArchitectureTimeline(repositoryId, { signal, ...params } = {}) { return this._arch('timeline', { repository_id: repositoryId, ...params }, signal); }
  getArchitectureCrossRepo(snapshotIds, mappings = [], { signal } = {}) {
    const q = new URLSearchParams();
    for (const id of snapshotIds) q.append('snapshot', id);
    for (const m of mappings) q.append('map', `${m.importer}|${m.package}|${m.provider}`);
    return this.request(`/api/v1/architecture/cross-repo?${q}`, { signal });
  }
  requestArchitectureAnalysis(body, { signal } = {}) {
    return this.request('/api/v1/architecture/analyses/request', { method: 'POST', body, signal });
  }
  cancelArchitectureAnalysis(analysisId, { signal } = {}) {
    return this.request(`/api/v1/architecture/analyses/${encodeURIComponent(analysisId)}/cancel`, { method: 'POST', body: {}, signal });
  }
  explainArchitectureNode(sid, nid, { signal } = {}) {
    return this.request(`/api/v1/architecture/snapshots/${encodeURIComponent(sid)}/nodes/${encodeURIComponent(nid)}/explain`, { method: 'POST', body: {}, signal });
  }

  // -- ci / test runs (leaf types for the topology view) -------------------
  getCi({ signal } = {}) {
    return this.request('/api/v1/ci', { signal });
  }

  // -- deployments (read-only staged rollout view) --------------------------
  getDeployments({ signal } = {}) {
    return this.request('/api/v1/deployments', { signal });
  }

  getCiReports({ signal, compact = false, provider_url, provider_repo_id, repository, run_number } = {}) {
    const query = new URLSearchParams();
    if (compact) query.set('compact', '1');
    for (const [key, value] of Object.entries({provider_url, provider_repo_id, repository, run_number})) {
      if (value !== undefined && value !== null) query.set(key, String(value));
    }
    return this.request(`/api/v1/ci/reports${query.size ? `?${query}` : ''}`, { signal });
  }

  getCiSummary({ days = 14, repository, branch, scope, start, end, mode, run_number, provider_url, provider_repo_id, signal } = {}) {
    const query = new URLSearchParams(mode==='runs'||mode==='hours'?{}:{days:String(days??14)});
    for (const [key, value] of Object.entries({ repository, branch, scope, start, end, mode, run_number, provider_url, provider_repo_id })) {
      if (value !== undefined && value !== null && value !== '') query.set(key, String(value));
    }
    return this.request(`/api/v1/ci/summary?${query}`, { signal });
  }

  getCiTests({ days = 14, repository, branch, test, scope, start, end, mode, run_number, provider_url, provider_repo_id, signal } = {}) {
    const query = new URLSearchParams(mode==='runs'||mode==='hours'?{}:{days:String(days??14)});
    for (const [key, value] of Object.entries({ repository, branch, test, scope, start, end, mode, run_number, provider_url, provider_repo_id })) {
      if (value !== undefined && value !== null && value !== '') query.set(key, String(value));
    }
    return this.request(`/api/v1/ci/tests?${query}`, { signal });
  }

  getCiPerformance({ days = 14, repository, branch, signal } = {}) {
    const query = new URLSearchParams({ days: String(days) });
    for (const [key, value] of Object.entries({ repository, branch })) {
      if (value) query.set(key, value);
    }
    return this.request(`/api/v1/ci/performance?${query}`, { signal });
  }

  /** Pipelines are paged server-side; see listServices for the merge behaviour. */
  getCiHistory({ signal, all = true } = {}) {
    return this._collectPages('/api/v1/ci/history', 'pipelines', { signal, all, limit: 2000,
      identity: (row) => (row?.run_number == null ? null : `${row.provider_repo_id ?? row.repo_id ?? row.repository}#${row.run_number}`) });
  }

  getCiPipeline(repository, number, { signal, providerUrl } = {}) {
    const query = new URLSearchParams({ repository, number: String(number), ...(providerUrl!==undefined?{provider_url:providerUrl}:{}) });
    return this.request(`/api/v1/ci/pipeline?${query}`, { signal });
  }

  getCiLog(repository, number, step, { signal, providerUrl } = {}) {
    const query = new URLSearchParams({ repository, number: String(number), step: String(step), ...(providerUrl!==undefined?{provider_url:providerUrl}:{}) });
    return this.request(`/api/v1/ci/log?${query}`, { signal });
  }

  // Lines of one step's live log around an indexed test; the server says plainly when the range is gone.
  getCiLogSlice(repository, number, step, { start, end, context = 40, expect = '', signal, providerUrl } = {}) {
    const query = new URLSearchParams({ repository, number: String(number), step: String(step), start: String(start), end: String(end), context: String(context), ...(expect ? { expect: String(expect).slice(0, 500) } : {}), ...(providerUrl!==undefined?{provider_url:providerUrl}:{}) });
    return this.request(`/api/v1/ci/log-slice?${query}`, { signal });
  }

  ciAction(repository, number, action, { signal, providerUrl } = {}) {
    return this.request('/api/v1/ci/actions', {
      method: 'POST', body: { repository, number, action, ...(providerUrl!==undefined?{provider_url:providerUrl}:{}) }, signal,
    });
  }

  debugCi(repository, number, sessionId, operationId, { signal, providerUrl, mode, test } = {}) {
    return this.request('/api/v1/ci/debug', {
      method: 'POST', body: { repository, number, session_id: sessionId, operation_id: operationId, ...(providerUrl!==undefined?{provider_url:providerUrl}:{}), ...(mode==='fix'||mode==='test'?{mode}:{}), ...(mode==='test'&&test?{test}:{}) }, signal,
    });
  }

  // Sandboxed CI fix agent. The control plane only records the request; a runner on a host does the work.
  ciFix(repository, number, operationId, { signal, providerUrl } = {}) {
    return this.request('/api/v1/ci/fix', {
      method: 'POST', body: { repository, number, operation_id: operationId, ...(providerUrl!==undefined?{provider_url:providerUrl}:{}) }, signal,
    });
  }

  listCiFix({ run, signal } = {}) {
    const query = new URLSearchParams(run ? { run } : {});
    return this.request(`/api/v1/ci/fix${query.size ? `?${query}` : ''}`, { signal });
  }

  getCiFix(id, { signal } = {}) {
    return this.request(`/api/v1/ci/fix/${encodeURIComponent(id)}`, { signal });
  }

  cancelCiFix(id, { signal } = {}) {
    return this.request(`/api/v1/ci/fix/${encodeURIComponent(id)}/cancel`, { method: 'POST', body: {}, signal });
  }

  getReview(id, { signal } = {}) {
    return this.request(`/api/v1/reviews/${encodeURIComponent(id)}`, { signal });
  }

  listReviews({ signal } = {}) {
    return this.request('/api/v1/reviews', { signal });
  }

  // Every open review, not limited to the newest page: a long-waiting review is the one that page drops.
  listWaitingReviews({ signal } = {}) {
    return this.request('/api/v1/reviews?needs_decision=1', { signal });
  }

  getTests() {
    return this.request('/api/v1/tests');
  }

  // -- health / self-observability -----------------------------------------
  health({ signal, probe } = {}) {
    // probe=true requests the O(1) liveness+capability shape (?probe=1) so the
    // nav probe on first paint never drags the heavy inspector/metrics payload.
    return this.request(probe ? '/api/v1/health?probe=1' : '/api/v1/health', { signal });
  }

  // -- Herdr Personal Assistant (Rakazo integration) -----------------------
  listAssistants({ signal } = {}) {
    return this.request('/api/v1/assistants', { signal });
  }
  createAssistant(body, { signal } = {}) {
    return this.request('/api/v1/assistants', { method: 'POST', body, signal });
  }
  getAssistant(id, { signal } = {}) {
    return this.request(`/api/v1/assistants/${encodeURIComponent(id)}`, { signal });
  }
  updateAssistant(id, patch, { signal } = {}) {
    return this.request(`/api/v1/assistants/${encodeURIComponent(id)}`, { method: 'PATCH', body: patch, signal });
  }
  archiveAssistant(id) {
    return this.request(`/api/v1/assistants/${encodeURIComponent(id)}`, { method: 'DELETE' });
  }
  listAssistantThreads(assistantId, { signal } = {}) {
    return this.request(`/api/v1/assistants/${encodeURIComponent(assistantId)}/threads`, { signal });
  }
  createThread(assistantId, title, { signal } = {}) {
    return this.request(`/api/v1/assistants/${encodeURIComponent(assistantId)}/threads`, { method: 'POST', body: { title }, signal });
  }
  getThread(assistantId, threadId, { signal } = {}) {
    return this.request(`/api/v1/assistants/${encodeURIComponent(assistantId)}/threads/${encodeURIComponent(threadId)}`, { signal });
  }
  sendAssistantMessage(assistantId, threadId, content) {
    return this.request(`/api/v1/assistants/${encodeURIComponent(assistantId)}/threads/${encodeURIComponent(threadId)}/messages`, { method: 'POST', body: { content } });
  }
  getRun(runId) {
    return this.request(`/api/v1/assistant-runs/${encodeURIComponent(runId)}`);
  }
  cancelRun(runId) {
    return this.request(`/api/v1/assistant-runs/${encodeURIComponent(runId)}/cancel`, { method: 'POST', body: {} });
  }
  getAssistantPermissions(assistantId, { signal } = {}) {
    return this.request(`/api/v1/assistants/${encodeURIComponent(assistantId)}/permissions`, { signal });
  }
  grantTool(assistantId, body, { signal } = {}) {
    return this.request(`/api/v1/assistants/${encodeURIComponent(assistantId)}/permissions`, { method: 'POST', body, signal });
  }
  listApprovals({ signal } = {}) {
    return this.request('/api/v1/assistant-approvals', { signal });
  }
  decideApproval(approvalId, decision) {
    return this.request(`/api/v1/assistant-approvals/${encodeURIComponent(approvalId)}/decision`, { method: 'POST', body: { decision } });
  }
  requestToolAction(runId, body) {
    return this.request(`/api/v1/assistant-runs/${encodeURIComponent(runId)}/tool`, { method: 'POST', body });
  }
  searchMemory(assistantId, query, { signal } = {}) {
    return this.request(`/api/v1/assistants/${encodeURIComponent(assistantId)}/memory?q=${encodeURIComponent(query)}`, { signal });
  }
  storeMemory(assistantId, body) {
    return this.request(`/api/v1/assistants/${encodeURIComponent(assistantId)}/memory`, { method: 'POST', body });
  }
  exportMemory(assistantId) {
    return this.request(`/api/v1/assistants/${encodeURIComponent(assistantId)}/memory/export`, { method: 'POST', body: {} });
  }
  forgetMemory(memoryId) {
    return this.request(`/api/v1/assistant-memory/${encodeURIComponent(memoryId)}`, { method: 'DELETE' });
  }
  assistantDiagnostics(assistantId, { signal } = {}) {
    return this.request(`/api/v1/assistants/${encodeURIComponent(assistantId)}/diagnostics`, { signal });
  }
  listRoutines({ signal } = {}) {
    return this.request('/api/v1/assistant-routines', { signal });
  }
  createRoutine(body, { signal } = {}) {
    return this.request('/api/v1/assistant-routines', { method: 'POST', body, signal });
  }
  triggerRoutine(routineId) {
    return this.request(`/api/v1/assistant-routines/${encodeURIComponent(routineId)}/trigger`, { method: 'POST', body: {} });
  }
  archiveRoutine(routineId) {
    return this.request(`/api/v1/assistant-routines/${encodeURIComponent(routineId)}`, { method: 'DELETE' });
  }
  correctMemory(memoryId, content) {
    return this.request(`/api/v1/assistant-memory/${encodeURIComponent(memoryId)}`, { method: 'PATCH', body: { content } });
  }
  listConnectors() {
    return this.request('/api/v1/assistant-connectors');
  }
  registerConnector(body) {
    return this.request('/api/v1/assistant-connectors', { method: 'POST', body });
  }
  archiveConnector(connectorId) {
    return this.request(`/api/v1/assistant-connectors/${encodeURIComponent(connectorId)}`, { method: 'DELETE' });
  }
  // The dashboard's connector check: the server opens its own bookkeeping run and takes the normal tool gate, so the
  // answer is a result, a refusal, or a 403 ``approval_needed`` (with the approval id and the dry-run text).
  testConnector(connectorId, body) {
    return this.request(`/api/v1/assistant-connectors/${encodeURIComponent(connectorId)}/test`, { method: 'POST', body });
  }
  executeApproval(approvalId) {
    return this.request(`/api/v1/assistant-approvals/${encodeURIComponent(approvalId)}/execute`, { method: 'POST', body: {} });
  }
  listProposals(status) {
    const q = status ? `?status=${encodeURIComponent(status)}` : '';
    return this.request(`/api/v1/assistant-proposals${q}`);
  }
  previewProposal(proposalId) {
    return this.request(`/api/v1/assistant-proposals/${encodeURIComponent(proposalId)}/preview`);
  }
  decideProposal(proposalId, decision) {
    return this.request(`/api/v1/assistant-proposals/${encodeURIComponent(proposalId)}/decision`, { method: 'POST', body: { decision } });
  }
  executeProposal(proposalId) {
    return this.request(`/api/v1/assistant-proposals/${encodeURIComponent(proposalId)}/execute`, { method: 'POST', body: {} });
  }
  listNotifications(state) {
    const q = state ? `?state=${encodeURIComponent(state)}` : '';
    return this.request(`/api/v1/assistant-notifications${q}`);
  }
  ackNotification(notificationId) {
    return this.request(`/api/v1/assistant-notifications/${encodeURIComponent(notificationId)}/ack`, { method: 'POST', body: {} });
  }
  connectorRequest(connectorId, body) {
    return this.request(`/api/v1/assistant-connectors/${encodeURIComponent(connectorId)}/request`, { method: 'POST', body });
  }
  // Read-only graph of the caller's assistants, delegations and the specialists they run on.
  assistantGraph({ signal } = {}) {
    return this.request('/api/v1/assistant-graph', { signal });
  }
  assistantTypes({ signal } = {}) {
    return this.request('/api/v1/assistant-types', { signal });
  }
  linkAssistant(id, parentId) {
    return this.request(`/api/v1/assistants/${encodeURIComponent(id)}/link`, { method: 'POST', body: { parent_id: parentId } });
  }
  unlinkAssistant(id) {
    return this.request(`/api/v1/assistants/${encodeURIComponent(id)}/unlink`, { method: 'POST', body: {} });
  }
  deleteAssistant(id, confirmName) {
    return this.request(`/api/v1/assistants/${encodeURIComponent(id)}/delete`, { method: 'POST', body: { confirm_name: confirmName } });
  }
  setupAssistant(id) {
    return this.request(`/api/v1/assistants/${encodeURIComponent(id)}/setup`, { method: 'POST', body: {} });
  }
  listDelegations() {
    return this.request('/api/v1/assistant-delegations');
  }
  delegate(body) {
    return this.request('/api/v1/assistant-delegations', { method: 'POST', body });
  }
  cancelDelegation(delegationId) {
    return this.request(`/api/v1/assistant-delegations/${encodeURIComponent(delegationId)}/cancel`, { method: 'POST', body: {} });
  }
  registerDelegationArtifact(delegationId, artifactRef) {
    return this.request(`/api/v1/assistant-delegations/${encodeURIComponent(delegationId)}/artifact`, { method: 'POST', body: { artifact_ref: artifactRef } });
  }
  // ---- Assistant apps (Gmail, Google Calendar), drafts and reminders. The client secret goes out in saveAppClient and never comes back.
  listApps() {
    return this.request('/api/v1/assistant-apps');
  }
  saveAppClient(provider, clientId, clientSecret) {
    return this.request(`/api/v1/assistant-apps/${encodeURIComponent(provider)}/client`, { method: 'PUT', body: { client_id: clientId, client_secret: clientSecret } });
  }
  connectApp(provider) {
    return this.request(`/api/v1/assistant-apps/${encodeURIComponent(provider)}/connect`, { method: 'POST', body: {} });
  }
  disconnectApp(provider) {
    return this.request(`/api/v1/assistant-apps/${encodeURIComponent(provider)}`, { method: 'DELETE' });
  }
  listCalendars(provider = 'google') {
    return this.request(`/api/v1/assistant-apps/${encodeURIComponent(provider)}/calendars`);
  }
  setBlockedCalendars(provider, ids) {
    return this.request(`/api/v1/assistant-apps/${encodeURIComponent(provider)}/blocked-calendars`, { method: 'PUT', body: { ids } });
  }
  listDrafts(provider = 'google') {
    return this.request(`/api/v1/assistant-apps/${encodeURIComponent(provider)}/drafts`);
  }
  discardDraft(provider, draftId) {
    return this.request(`/api/v1/assistant-apps/${encodeURIComponent(provider)}/drafts/${encodeURIComponent(draftId)}`, { method: 'DELETE' });
  }
  listReminders() {
    return this.request('/api/v1/assistant-reminders');
  }
  cancelReminder(reminderId) {
    return this.request(`/api/v1/assistant-reminders/${encodeURIComponent(reminderId)}`, { method: 'DELETE' });
  }
}
