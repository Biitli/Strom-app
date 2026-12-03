// Fotos im Browser verkleinern, Live-kWh beim Endstand, Doppelklick-Schutz.
(function () {
  const MAX = 1280;

  function loadImage(file) {
    return new Promise((resolve, reject) => {
      const img = new Image();
      img.onload = () => resolve(img);
      img.onerror = reject;
      img.src = URL.createObjectURL(file);
    });
  }

  document.querySelectorAll('.photo-field').forEach((field) => {
    const input = field.querySelector('input[type=file]');
    const hidden = field.querySelector('input[name=photo_data]');
    const preview = field.querySelector('.photo-preview');
    const label = field.querySelector('.photo-label');
    input.addEventListener('change', async () => {
      const file = input.files && input.files[0];
      if (!file) return;
      try {
        const img = await loadImage(file);
        const scale = Math.min(1, MAX / Math.max(img.naturalWidth, img.naturalHeight));
        const canvas = document.createElement('canvas');
        canvas.width = Math.round(img.naturalWidth * scale);
        canvas.height = Math.round(img.naturalHeight * scale);
        canvas.getContext('2d').drawImage(img, 0, 0, canvas.width, canvas.height);
        hidden.value = canvas.toDataURL('image/jpeg', 0.75);
        input.value = '';            // Original nicht zusätzlich hochladen
        preview.src = hidden.value;
        preview.hidden = false;
        label.textContent = '📷 Anderes Foto';
      } catch (e) {
        // Browser kann das Bild nicht lesen: Original wird normal hochgeladen.
        label.textContent = '📷 Foto gewählt';
      }
    });
  });

  document.querySelectorAll('.reading-form').forEach((form) => {
    const start = parseFloat(form.dataset.start);
    const max = parseFloat(form.dataset.max);
    const input = form.querySelector('input[name=reading]');
    const out = form.querySelector('.live-kwh');
    const confirmBox = form.querySelector('.confirm');
    input.addEventListener('input', () => {
      const v = parseFloat(input.value.replace(/['’\s]/g, '').replace(',', '.'));
      if (isNaN(v)) { out.hidden = true; confirmBox.hidden = true; return; }
      const kwh = v - start;
      out.hidden = false;
      out.textContent = kwh < 0 ? 'Kleiner als der Anfangsstand – bitte prüfen.'
                                : 'Verbrauch: ' + kwh.toFixed(2) + ' kWh';
      confirmBox.hidden = !(kwh > max);
    });
  });

  document.querySelectorAll('form').forEach((form) => {
    form.addEventListener('submit', (ev) => {
      if (ev.defaultPrevented) return;
      setTimeout(() => form.querySelectorAll('button').forEach((b) => { b.disabled = true; }), 0);
    });
  });

  document.querySelectorAll('[data-copy]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const el = document.querySelector(btn.dataset.copy);
      el.select();
      try { await navigator.clipboard.writeText(el.value); } catch (e) { document.execCommand('copy'); }
      btn.textContent = 'Kopiert ✓';
    });
  });
})();
