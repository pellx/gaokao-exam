(function () {
  const panel = document.createElement('section');
  panel.id = 'question-search-panel';
  panel.style.cssText = 'margin:1rem auto;padding:1rem;max-width:1100px;border:1px solid #ccd6e0;border-radius:10px;background:#f8fbff';
  panel.innerHTML = '<h2>题目检索</h2><form><input name="q" placeholder="例如：找一道一模生物里考细胞核核孔运输的题"/><button>解析</button></form><div class="search-understanding"></div><div class="search-results"></div>';
  document.body.prepend(panel);
  const form = panel.querySelector('form');
  const input = panel.querySelector('input');
  const understanding = panel.querySelector('.search-understanding');
  const results = panel.querySelector('.search-results');
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    results.textContent = '';
    const raw_text = input.value.trim();
    if (!raw_text) return;
    try {
      const parsed = await fetch('/search/parse', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({raw_text})}).then(r => r.json());
      understanding.textContent = `这样理解：${parsed.intent.topic || '找题'}，条件 ${JSON.stringify(parsed.filters)}${parsed.warnings?.length ? '。' + parsed.warnings.join('，') : ''}`;
      const confirm = document.createElement('button');
      confirm.textContent = '确认搜索';
      understanding.append(' ', confirm);
      confirm.onclick = async () => {
        confirm.disabled = true;
        const data = await fetch('/search/execute', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({query: parsed, limit: parsed.filters.limit || 10})}).then(r => r.json());
        results.replaceChildren(...(data.results || []).map(item => {
          const row = document.createElement('article');
          row.innerHTML = `<b>${item.title || ''} · ${item.question_path}</b><p>${item.stem || ''}</p><small>${item.source_path || ''}</small>`;
          return row;
        }));
        if (!data.results?.length) results.textContent = '没有符合条件的题目';
      };
    } catch (error) {
      understanding.textContent = '搜索服务暂不可用，请确认后端已启动。';
    }
  });
})();
