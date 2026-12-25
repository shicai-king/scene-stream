import scenes from '../../configs/scenes.json';

// Put the four changes from the matched replay first. Other scenes follow in ID order.
const preferred = [9, 5, 0, 8, 1];
const examples = [
  ...preferred.map(id => scenes[id]),
  ...scenes.filter(scene => !preferred.includes(scene.id)),
];

export function setupPresets() {
  const panel = document.querySelector<HTMLElement>('.inspiration');
  if (!panel) return;
  const label = document.createElement('span');
  label.textContent = '选择示例后点发送';
  panel.replaceChildren(label);
  for (const {name, prompt, clip_caption} of examples) {
    if (!name || !clip_caption) continue;
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = name;
    button.dataset.prompt = prompt;
    panel.append(button);
  }
}
