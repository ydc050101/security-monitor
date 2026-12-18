'use strict';
(() => {
  const byId = id => document.getElementById(id);
  const node = (tag, text) => { const n = document.createElement(tag); n.textContent = text; return n; };
  const percent = n => n == null ? '暂无样本' : `${(n * 100).toFixed(1)}%`;
  let report = null;
  function metrics(target, rows) {
    const box = node('div', ''); box.className = 'field-metrics';
    for (const [label, value] of rows) {
      const item = node('div', ''); item.append(node('strong', String(value)), node('span', label)); box.append(item);
    }
    target.replaceChildren(box);
  }
  function template() { byId('evaluationTemplate').href = `/api/evaluation/template?day=${encodeURIComponent(byId('dutyReportDay').value)}`; }
  byId('dutyReportDay').addEventListener('change', template); template();
  byId('evaluationFile').addEventListener('change', () => {
    report = null; byId('evaluationDownload').disabled = true;
    byId('evaluationResults').replaceChildren(); byId('evaluationStatus').textContent = '已选择新文件，请计算评测。';
  });
  byId('evaluationRun').addEventListener('click', async () => {
    const file = byId('evaluationFile').files[0];
    if (!file) { byId('evaluationStatus').textContent = '请先选择已标注的 JSON 文件。'; return; }
    if (file.size > 2 * 1024 * 1024) { byId('evaluationStatus').textContent = '文件不能超过 2 MB。'; return; }
    const button = byId('evaluationRun'); button.disabled = true;
    const input = byId('evaluationFile'); input.disabled = true;
    report = null; byId('evaluationDownload').disabled = true; byId('evaluationResults').replaceChildren();
    byId('evaluationStatus').textContent = '正在核对标注时段与事件库……';
    try {
      const response = await fetch('/api/evaluation/report', {method:'POST', headers:{'Content-Type':'application/json'}, body:await file.text(), signal:AbortSignal.timeout(30000)});
      if (!response.ok) { const error = await response.json(); throw Error(typeof error.detail === 'string' ? error.detail : '评测请求失败'); }
      report = await response.json(); const s = report.summary;
      metrics(byId('evaluationResults'), [ ['事件精确率',percent(s.precision)], ['事件召回率',percent(s.recall)],
        ['命中 / 误报 / 漏报',`${s.true_positive} / ${s.false_positive} / ${s.false_negative}`],
        ['标注覆盖率',percent(s.annotation_coverage)], ['每岗位小时误报',s.false_positives_per_post_hour?.toFixed(2) ?? '暂无样本'],
        ['达到阈值后平均延迟',s.mean_trigger_delay_seconds == null ? '未标注阈值时刻' : `${s.mean_trigger_delay_seconds.toFixed(1)} 秒`] ]);
      const table = node('table',''); table.className = 'health-table';
      const head = node('tr',''); ['摄像头 / 岗位','场景','命中 / 误报 / 漏报'].forEach(t=>head.append(node('th',t))); table.append(head);
      for (const g of report.groups) { const row = node('tr',''); row.append(node('td',`${g.camera_id} / ${g.workstation_id ?? '整幅 ROI'}`),node('td',g.condition || '未分类'),node('td',`${g.true_positive} / ${g.false_positive} / ${g.false_negative}`)); table.append(row); }
      const wrap = node('div',''); wrap.className = 'health-table-wrap'; wrap.append(table); byId('evaluationResults').append(wrap);
      byId('evaluationStatus').textContent = report.note; byId('evaluationDownload').disabled = false;
    } catch (error) { byId('evaluationStatus').textContent = error.message || '评测失败，请检查后端连接。'; }
    finally { button.disabled = false; input.disabled = false; }
  });
  byId('evaluationDownload').addEventListener('click', () => {
    if (!report) return;
    const url = URL.createObjectURL(new Blob([JSON.stringify(report,null,2)],{type:'application/json'}));
    const a = node('a',''); a.href=url; a.download='field-evaluation-report.json'; a.click(); setTimeout(()=>URL.revokeObjectURL(url),1000);
  });
  byId('evidenceAuditRun').addEventListener('click', async () => {
    const button = byId('evidenceAuditRun'); button.disabled = true;
    byId('evidenceAuditStatus').textContent = '正在检查证据文件……';
    byId('evidenceAuditResults').replaceChildren();
    try {
      const response = await fetch('/api/operations/evidence-integrity',{cache:'no-store',signal:AbortSignal.timeout(30000)});
      if (!response.ok) throw Error('巡检失败，请检查事件库和影像目录。');
      const data = await response.json(), c = data.counts;
      metrics(byId('evidenceAuditResults'),[['事件数',c.events],['有引用文件',c.referenced_files],['存在且非空',c.available],['文件缺失',c.missing],['空文件 / 不安全路径',`${c.empty} / ${c.unsafe}`],['无引用影像',c.orphan_files]]);
      for (const issue of data.issues) { const p=node('p',`${issue.event_id} · ${issue.media} · ${{missing:'文件缺失',empty:'文件为空',unsafe:'路径不安全'}[issue.reason] || issue.reason}`);p.className='field-audit-issue';byId('evidenceAuditResults').append(p); }
      byId('evidenceAuditStatus').textContent = `${new Date(data.observed_at*1000).toLocaleString('zh-CN')} · ${data.note}${data.issues_truncated ? ' 问题列表仅展示前 100 条。' : ''}`;
    } catch(error) { byId('evidenceAuditStatus').textContent = error.message; }
    finally { button.disabled = false; }
  });
})();
