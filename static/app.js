/* 手摇纸带琴裁接工坊 —— 单页工作台前端（原生 JS，无构建依赖）。 */
"use strict";

const $ = (sel) => document.querySelector(sel);

async function api(path, body) {
  const resp = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body || {}),
  });
  let data;
  try {
    data = await resp.json();
  } catch (e) {
    throw new Error(`服务返回非 JSON（HTTP ${resp.status}）`);
  }
  if (!resp.ok && data && data.error) throw new Error(data.error);
  return data;
}

function showBanner(kind, text) {
  const el = $("#banner");
  el.className = `banner ${kind}`;
  el.textContent = text;
  clearTimeout(showBanner._t);
  showBanner._t = setTimeout(() => el.classList.add("hidden"), 9000);
}

function esc(v) {
  return String(v ?? "").replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));
}

function pill(status) {
  const map = {
    active: "在库待剪", pending: "待剪", done: "已接好", repaired: "已修复",
    superseded: "被替换", withdrawn: "已撤下", completed: "已完工",
    out: "借出中", returned: "已归还", failed: "重排失败",
  };
  return `<span class="pill ${esc(status)}">${esc(map[status] || status)}</span>`;
}

function lockForms(locked) {
  $("#form-plan").querySelectorAll("input,button").forEach((el) => { el.disabled = locked; });
  // 错孔上报在借出期间仍可用，故不锁 #form-report；重试入口由 render() 控制。
}

function render(state) {
  const loan = state.active_loan;
  const locked = !!loan;

  // 顶部状态
  const badge = $("#tape-badge");
  if (!state.settings) {
    badge.textContent = "未建档"; badge.className = "badge idle";
  } else if (locked) {
    badge.textContent = `借出中 · ${esc(loan.borrower_name)}（${esc(loan.receipt_no)}）`;
    badge.className = "badge out";
  } else {
    badge.textContent = state.active_defect_columns.length
      ? `在库 · ${state.active_defect_columns.length} 个待修错孔`
      : "在库 · 无待修错孔";
    badge.className = "badge in_stock";
  }
  $("#server-time").textContent = `服务时间 ${state.server_time}`;

  // 建档表单锁定
  lockForms(locked);

  // 借还区
  $("#loan-instock").classList.toggle("hidden", locked);
  $("#loan-out").classList.toggle("hidden", !locked);
  if (locked) {
    $("#out-receipt").textContent = loan.receipt_no;
    $("#out-borrower").textContent = loan.borrower_name;
    $("#out-contact").textContent = loan.borrower_contact;
    $("#out-lent-at").textContent = loan.lent_at;
    $("#out-note-line").classList.toggle("hidden", !loan.note);
    $("#out-note").textContent = loan.note || "";
    $("#form-return").querySelector("[name=receipt_no]").value = loan.receipt_no;
  }

  // 重排失败后的重试入口（在库、有在册错孔、无可用清单时给出）
  const needRetry = !locked && state.active_defect_columns.length > 0 &&
    (!state.active_plan || state.active_plan.status !== "active");
  $("#retry-replan").classList.toggle("hidden", !needRetry);

  // 错孔上报提示
  const hint = $("#report-hint");
  if (locked) {
    hint.innerHTML = `借出期间照收错孔，不重排。应联系领用人：<b>${esc(loan.borrower_name)}
      （${esc(loan.borrower_contact)}，借条 ${esc(loan.receipt_no)}）</b>`;
  } else if (state.defect_loans && state.defect_loans.length) {
    const who = state.defect_loans
      .map((l) => `${esc(l.borrower_name)}（${esc(l.borrower_contact)} / ${esc(l.receipt_no)}）`)
      .join("；");
    hint.innerHTML = `在册错孔来自历史借出单，可联系：${who}`;
  } else {
    hint.textContent = "在库期间上报错孔会立即按原规则补后重排。";
  }
  $("#active-defects").textContent = state.active_defect_columns.length
    ? state.active_defect_columns.join("、") : "无";

  // 错孔表
  $("#table-defects tbody").innerHTML = (state.recent_defects || []).map((d) => `
    <tr>
      <td>${esc(d.column_no)}</td>
      <td>${pill(d.status)}</td>
      <td>${esc(d.source)}</td>
      <td>${esc(d.created_at)}</td>
      <td>${d.loan_id ? `<code>${esc(loanReceipt(state, d.loan_id))}</code>` : "—"}</td>
    </tr>`).join("") || `<tr><td colspan="5" class="muted">暂无错孔记录</td></tr>`;

  // 待剪清单
  renderPlan(state);

  // 借还记录
  $("#table-loans tbody").innerHTML = (state.loans || []).map((l) => {
    const replan = l.status === "returned"
      ? (l.return_ok ? '<span class="pill completed">重排成功</span>'
                     : '<span class="pill failed">重排失败/无解</span>')
      : pill(l.status);
    const defects = l.status === "returned"
      ? `${l.return_defect_count} 个${l.return_defect_columns.length
          ? "：" + l.return_defect_columns.join("、") : ""}`
      : "—";
    return `<tr>
      <td><code>${esc(l.receipt_no)}</code></td>
      <td>${esc(l.borrower_name)}<br><span class="muted">${esc(l.borrower_contact)}</span></td>
      <td>${esc(l.lent_at)}</td>
      <td>${esc(l.returned_at || "—")}</td>
      <td>${replan}${l.return_reason ? `<br><span class="muted">${esc(l.return_reason)}</span>` : ""}</td>
      <td>${esc(defects)}</td>
    </tr>`;
  }).join("") || `<tr><td colspan="6" class="muted">暂无借还记录</td></tr>`;

  // 历史方案
  $("#table-plans tbody").innerHTML = (state.plans || []).map((p) => `
    <tr>
      <td>#${p.id}</td>
      <td>${pill(p.status)}</td>
      <td>${p.done_count}/${p.patch_count} 接好</td>
      <td>${esc(p.created_at)}${p.reason ? `<br><span class="muted">${esc(p.reason)}</span>` : ""}</td>
    </tr>`).join("") || `<tr><td colspan="4" class="muted">暂无方案</td></tr>`;

  // 事件
  $("#event-list").innerHTML = (state.events || []).map((e) => `
    <li>${esc(e.created_at)} <b>${esc(e.kind)}</b> <code>${esc(e.detail_json)}</code></li>`).join("")
    || "<li>暂无事件</li>";
}

function loanReceipt(state, loanId) {
  const l = (state.loans || []).find((x) => x.id === loanId);
  return l ? l.receipt_no : `#${loanId}`;
}

function renderPlan(state) {
  const body = $("#plan-body");
  const plan = state.active_plan;
  if (!plan) {
    body.innerHTML = `<p class="muted">当前没有待剪清单${
      state.active_defect_columns.length ? "（存在待修错孔，等待重排）。" : "。"}</p>`;
    return;
  }
  const rows = plan.patches.map((p) => `
    <div class="patch-row ${esc(p.status)}">
      <span class="grow">补段 #${p.id}（方案内第 ${p.seq} 段）：换第
        <b>${p.first_column}..${p.last_column}</b> 列，长度 ${p.length}；
        接缝 [${p.seams.map((s) => s.position).join(", ") || "无内部接缝"}]
      </span>
      ${p.status === "pending"
        ? `<button class="primary" data-complete="${p.id}" ${state.active_loan ? "disabled" : ""}>确认接好</button>`
        : pill(p.status)}
    </div>`).join("");
  body.innerHTML = `
    <p class="muted">方案 #${plan.id} · ${pill(plan.status)} ·
      参数：${plan.config.total_columns} 列 / 间距 ≥ ${plan.config.min_gap}</p>
    ${rows}`;
}

async function refresh() {
  const r = await fetch("/api/state");
  render(await r.json());
}

// --- 事件绑定 -------------------------------------------------------------

$("#form-plan").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const fd = new FormData(ev.target);
  try {
    const data = await api("/api/plan", Object.fromEntries(fd));
    showBanner(data.ok ? "ok" : "err",
      data.ok ? `初排方案 #${data.plan_id} 已生成，待剪清单已下发。`
              : `排版无解，清单已撤下：${data.reason || ""}`);
  } catch (e) { showBanner("err", e.message); }
  refresh();
});

$("#form-lend").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const fd = new FormData(ev.target);
  try {
    const data = await api("/api/loans/lend", Object.fromEntries(fd));
    showBanner("ok", `已开借条 ${data.loan.receipt_no}：纸带交给 ${data.loan.borrower_name}。`);
    ev.target.reset();
  } catch (e) { showBanner("err", e.message); }
  refresh();
});

$("#form-return").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const fd = new FormData(ev.target);
  try {
    const data = await api("/api/loans/return", Object.fromEntries(fd));
    if (data.duplicate) {
      showBanner("info", data.message);
    } else if (data.replan.ok) {
      showBanner("ok", `借条 ${data.loan.receipt_no} 已归还，重排成功，新清单 #${data.replan.plan_id} 已下发。`);
    } else {
      showBanner("err", `纸带已收回（借条 ${data.loan.receipt_no}），但重排未成功：${data.replan.reason || ""} 错孔已保留，可重新排版。`);
    }
  } catch (e) { showBanner("err", e.message); }
  refresh();
});

$("#form-report").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const fd = new FormData(ev.target);
  try {
    const data = await api("/api/report", Object.fromEntries(fd));
    if (data.mode === "registered_only") {
      showBanner("info", data.message);
    } else {
      showBanner(data.ok ? "ok" : "err",
        data.ok ? "错孔已登记并完成补后重排。" : `重排无解，清单已撤下：${data.reason || ""}`);
    }
    ev.target.reset();
  } catch (e) { showBanner("err", e.message); }
  refresh();
});

$("#btn-replan").addEventListener("click", async () => {
  try {
    const data = await api("/api/replan", {});
    showBanner(data.ok ? "ok" : "err",
      data.ok ? `重排成功，新清单 #${data.plan_id} 已下发。`
              : `仍然无解：${data.reason || ""}`);
  } catch (e) { showBanner("err", e.message); }
  refresh();
});

$("#plan-body").addEventListener("click", async (ev) => {
  const id = ev.target.getAttribute && ev.target.getAttribute("data-complete");
  if (!id) return;
  try {
    const data = await api(`/api/patches/${id}/complete`, {});
    showBanner("ok", `补段 #${id} 已确认接好，覆盖错孔已消去。`);
    if (data.state.active_plan && data.state.active_plan.status === "completed") {
      showBanner("ok", "本方案全部补段接好，方案完工。");
    }
  } catch (e) { showBanner("err", e.message); }
  refresh();
});

$("#btn-reset").addEventListener("click", async () => {
  if (!confirm("确认清空全部演示数据（含借还记录）？")) return;
  await api("/api/reset", {});
  showBanner("info", "演示数据已清空。");
  refresh();
});

refresh().catch((e) => showBanner("err", `加载失败：${e.message}`));
