export function renderPlanCard(doc, container, approval, onDecide) {
  const root = doc.createElement('div');
  root.className = 'plan-card';
  root.dataset.planCard = '1';

  const header = doc.createElement('div');
  header.className = 'plan-card-title';
  header.textContent = '📋 实施计划待审批（批准后退出只读模式）';

  const body = doc.createElement('pre');
  body.className = 'plan-card-body';
  body.textContent = String(approval?.text || '');

  const actions = doc.createElement('div');
  actions.className = 'plan-card-actions';
  const specs = [
    ['approve', '批准执行', 'btn primary sm'],
    ['revise', '修改计划', 'btn subtle sm'],
    ['reject', '拒绝', 'btn danger sm'],
  ];
  for (const [decision, label, cls] of specs) {
    const btn = doc.createElement('button');
    btn.type = 'button';
    btn.className = cls;
    btn.dataset.planDecision = decision;
    btn.textContent = label;
    btn.addEventListener('click', () => {
      if (typeof onDecide === 'function') {
        onDecide(decision);
      }
    });
    actions.appendChild(btn);
  }

  root.append(header, body, actions);
  if (container) {
    container.replaceChildren(root);
  }
  return root;
}
