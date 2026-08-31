
(() => {
  "use strict";

  const state = {
    versionId: null,
    suggestions: [],
    schema: null,
    imageRefs: new Map(),
    jobId: null,
    artifactId: null,
  };
  const $ = (id) => document.getElementById(id);
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const requestId = () => (globalThis.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(16).slice(2)}`);

  function showError(message) {
    const box = $("errorBox");
    box.textContent = message;
    box.classList.remove("hidden");
  }
  function clearError() { $("errorBox").classList.add("hidden"); }
  function setConnection(text, kind = "") {
    const node = $("connectionState");
    node.textContent = text;
    node.className = `status-pill ${kind}`;
  }
  function authHeaders(json = false) {
    const headers = { "X-Request-ID": requestId() };
    const token = $("token").value.trim();
    if (token) headers.Authorization = `Bearer ${token}`;
    else headers["X-ReportFlow-Demo-Tenant"] = $("tenant").value.trim();
    if (json) headers["Content-Type"] = "application/json";
    return headers;
  }
  async function api(path, options = {}) {
    const headers = { ...authHeaders(Boolean(options.json)), ...(options.headers || {}) };
    const response = await fetch(path, { ...options, headers });
    const responseRequestId = response.headers.get("X-Request-ID") || "";
    if (!response.ok) {
      let body = {};
      try { body = await response.json(); } catch (_) {}
      const message = body.message || `请求失败（HTTP ${response.status}）`;
      throw new Error(`${message}${responseRequestId ? `，Request ID: ${responseRequestId}` : ""}`);
    }
    if (response.status === 204) return null;
    const type = response.headers.get("content-type") || "";
    return type.includes("application/json") ? response.json() : response;
  }
  function setBusy(button, busy) {
    button.disabled = busy;
    if (busy) setConnection("处理中", "busy");
    else setConnection("已连接", "ok");
  }
  function annotationFor(suggestion) {
    return (suggestion.targets || []).map((target) => ({
      block_id: target.block_id,
      block_uid: target.block_uid,
      field_key: suggestion.field_key,
      field_label: suggestion.field_label,
      field_type: suggestion.field_type,
      required: Boolean(suggestion.required),
      replace_mode: suggestion.replace_mode || "after_label",
    }));
  }
  function renderSuggestions() {
    const list = $("suggestionList");
    list.replaceChildren();
    state.suggestions.forEach((suggestion, index) => {
      const label = document.createElement("label");
      label.className = "suggestion-card";
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.checked = true;
      checkbox.dataset.index = String(index);
      const body = document.createElement("span");
      const title = document.createElement("span");
      title.className = "suggestion-title";
      title.textContent = `${suggestion.field_label}（${suggestion.field_type}）`;
      const meta = document.createElement("span");
      meta.className = "suggestion-meta";
      meta.textContent = `${suggestion.field_key} · ${suggestion.targets?.length || 0} 个目标 · 置信度 ${Math.round((suggestion.confidence || 0) * 100)}%`;
      body.append(title, document.createElement("br"), meta);
      label.append(checkbox, body);
      list.append(label);
    });
  }
  function inputForField(field) {
    const wrapper = document.createElement("div");
    wrapper.className = "data-field";
    const label = document.createElement("label");
    label.textContent = `${field.field_label}${field.required ? " *" : ""}`;
    let input;
    if (field.field_type === "textarea") input = document.createElement("textarea");
    else if (field.field_type === "select") {
      input = document.createElement("select");
      (field.options || []).forEach((option) => {
        const node = document.createElement("option");
        node.value = option;
        node.textContent = option;
        input.append(node);
      });
    } else {
      input = document.createElement("input");
      input.type = field.field_type === "number" ? "number" : field.field_type === "date" ? "date" : "text";
    }
    input.id = `field-${field.field_key}`;
    input.name = field.field_key;
    input.value = field.default_value || "";
    input.dataset.fieldKey = field.field_key;
    label.append(input);
    wrapper.append(label);
    return wrapper;
  }
  function imageInputForField(field) {
    const wrapper = document.createElement("div");
    wrapper.className = "data-field";
    const title = document.createElement("div");
    title.className = "suggestion-title";
    title.textContent = `${field.field_label}${field.required ? " *" : ""}`;
    const row = document.createElement("div");
    row.className = "image-upload";
    const picker = document.createElement("label");
    picker.textContent = "选择图片";
    const input = document.createElement("input");
    input.type = "file";
    input.accept = "image/png,image/jpeg,image/gif,image/bmp,image/tiff";
    picker.append(input);
    const upload = document.createElement("button");
    upload.type = "button";
    upload.textContent = "上传图片";
    const stateNode = document.createElement("span");
    stateNode.className = "asset-state";
    upload.addEventListener("click", async () => {
      clearError();
      if (!input.files?.[0]) { showError("请先选择图片"); return; }
      setBusy(upload, true);
      try {
        const form = new FormData();
        form.append("file", input.files[0]);
        const asset = await api("/api/v1/image-assets", { method: "POST", body: form });
        state.imageRefs.set(field.field_key, asset.asset_id);
        stateNode.textContent = `已上传：${asset.asset_id.slice(0, 12)}…`;
      } catch (error) { showError(error.message); }
      finally { setBusy(upload, false); }
    });
    row.append(picker, upload, stateNode);
    wrapper.append(title, row);
    return wrapper;
  }
  function renderForm() {
    const form = $("dataForm");
    form.replaceChildren();
    (state.schema?.fields || []).forEach((field) => {
      form.append(field.field_type === "image" ? imageInputForField(field) : inputForField(field));
    });
    $("formSection").classList.remove("hidden");
  }
  async function loadTemplate(versionId) {
    state.versionId = versionId;
    const [suggestions, detail] = await Promise.all([
      api(`/api/v1/templates/${versionId}/suggestions`),
      api(`/api/v1/templates/${versionId}`),
    ]);
    state.suggestions = suggestions.suggestions || [];
    state.schema = detail.form_schema || { fields: [] };
    renderSuggestions();
    $("suggestionSection").classList.remove("hidden");
    $("formSection").classList.add("hidden");
    $("artifactSection").classList.add("hidden");
  }

  $("templateForm").addEventListener("submit", async (event) => {
    event.preventDefault(); clearError();
    const file = $("templateFile").files?.[0];
    if (!file) return;
    const button = event.submitter;
    setBusy(button, true);
    try {
      const form = new FormData(); form.append("file", file);
      const result = await api("/api/v1/templates", { method: "POST", body: form });
      $("templateSummary").textContent = `已解析 ${result.original_filename}，版本 ${result.template_version_id}`;
      await loadTemplate(result.template_version_id);
    } catch (error) { showError(error.message); setConnection("连接失败", ""); }
    finally { setBusy(button, false); }
  });

  $("saveAnnotations").addEventListener("click", async (event) => {
    clearError(); setBusy(event.currentTarget, true);
    try {
      const selected = [...document.querySelectorAll("#suggestionList input[type=checkbox]:checked")]
        .map((node) => state.suggestions[Number(node.dataset.index)])
        .flatMap(annotationFor);
      const result = await api(`/api/v1/templates/${state.versionId}/annotations`, {
        method: "PUT", json: true, body: JSON.stringify({ annotations: selected }),
      });
      state.schema = result.form_schema || { fields: [] };
      renderForm();
      $("jobSummary").textContent = `已保存 ${selected.length} 个字段目标。`;
    } catch (error) { showError(error.message); }
    finally { setBusy(event.currentTarget, false); }
  });

  $("generateReport").addEventListener("click", async (event) => {
    clearError(); setBusy(event.currentTarget, true);
    try {
      const formData = {};
      for (const field of state.schema?.fields || []) {
        if (field.field_type === "image") {
          if (state.imageRefs.has(field.field_key)) formData[field.field_key] = { asset_id: state.imageRefs.get(field.field_key) };
        } else {
          formData[field.field_key] = document.getElementById(`field-${field.field_key}`)?.value || "";
        }
      }
      const job = await api("/api/v1/generation-jobs", {
        method: "POST", json: true,
        headers: { "Idempotency-Key": `ui-${requestId()}` },
        body: JSON.stringify({ template_version_id: state.versionId, form_data: formData }),
      });
      state.jobId = job.job_id;
      $("jobSummary").textContent = `任务 ${job.job_id}：${job.status}`;
      await pollJob();
    } catch (error) { showError(error.message); }
    finally { setBusy(event.currentTarget, false); }
  });

  async function pollJob() {
    const deadline = Date.now() + 120000;
    const cancelButton = $("cancelGeneration");
    cancelButton.classList.remove("hidden");
    try {
      while (Date.now() < deadline) {
        const job = await api(`/api/v1/generation-jobs/${state.jobId}`);
        $("jobSummary").textContent = `任务 ${state.jobId}：${job.status}`;
        if (job.status === "succeeded") {
          state.artifactId = job.artifact_id;
          $("artifactSummary").textContent = `生成完成，产物 ${state.artifactId}`;
          $("artifactSection").classList.remove("hidden");
          return;
        }
        if (job.status === "canceled") {
          $("jobSummary").textContent = `任务 ${state.jobId}：已取消`;
          return;
        }
        if (job.status === "failed_final") throw new Error(job.error_message || "生成任务失败");
        await sleep(1000);
      }
      throw new Error("生成任务等待超时，请稍后按任务 ID 查询");
    } finally {
      cancelButton.classList.add("hidden");
    }
  }

  $("cancelGeneration").addEventListener("click", async (event) => {
    if (!state.jobId) return;
    clearError(); setBusy(event.currentTarget, true);
    try {
      const job = await api(`/api/v1/generation-jobs/${state.jobId}/cancel`, {
        method: "POST",
      });
      $("jobSummary").textContent = `任务 ${job.job_id}：已取消`;
    } catch (error) { showError(error.message); }
    finally { setBusy(event.currentTarget, false); }
  });

  $("downloadArtifact").addEventListener("click", async (event) => {
    clearError(); setBusy(event.currentTarget, true);
    try {
      const response = await api(`/api/v1/artifacts/${state.artifactId}/download`);
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url; link.download = `report-${state.jobId}.docx`;
      document.body.append(link); link.click(); link.remove(); URL.revokeObjectURL(url);
    } catch (error) { showError(error.message); }
    finally { setBusy(event.currentTarget, false); }
  });
})();
