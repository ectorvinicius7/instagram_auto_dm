(() => {
  const responseFields = document.querySelector('.responses');
  const addResponseButton = document.querySelector('#add-response');

  if (!responseFields || !addResponseButton) {
    return;
  }

  let nextResponseIndex = Number(responseFields.children.length);

  function updateAddResponseButton() {
    const fields = responseFields.querySelectorAll('textarea[name="respostas"]');
    addResponseButton.hidden = fields.length >= 5 || Array.from(fields).some(field => !field.value.trim());
  }

  addResponseButton.addEventListener('click', () => {
    if (responseFields.querySelectorAll('textarea[name="respostas"]').length >= 5) {
      return;
    }

    const entry = document.createElement('div');
    entry.className = 'response-entry';

    const label = document.createElement('label');
    label.htmlFor = `resposta-${nextResponseIndex}`;
    label.textContent = `Resposta pública ${nextResponseIndex + 1}`;

    const textarea = document.createElement('textarea');
    textarea.id = `resposta-${nextResponseIndex}`;
    textarea.name = 'respostas';
    textarea.maxLength = 1000;

    const removeButton = document.createElement('button');
    removeButton.className = 'secondary remove-response';
    removeButton.type = 'button';
    removeButton.textContent = 'Remover resposta';

    entry.append(label, textarea, removeButton);
    responseFields.append(entry);
    nextResponseIndex += 1;
    textarea.focus();
    updateAddResponseButton();
  });

  responseFields.addEventListener('input', updateAddResponseButton);
  responseFields.addEventListener('click', event => {
    if (event.target instanceof Element && event.target.matches('.remove-response')) {
      event.target.closest('.response-entry').remove();
      updateAddResponseButton();
    }
  });

  updateAddResponseButton();
})();
