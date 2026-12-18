function updatePhotoPreview(form) {
    const input = form.querySelector('[data-photo-input]');
    if (!input) return;
    const preview = form.querySelector('[data-photo-preview]');
    const current = form.querySelector('[data-current-photo]');
    const removal = form.querySelector('[data-remove-photo]');
    if (preview.src.startsWith('blob:')) URL.revokeObjectURL(preview.src);
    preview.removeAttribute('src');
    preview.hidden = true;
    const file = input.files[0];
    if (file && !removal?.checked && file.size <= 10 * 1024 * 1024 &&
        ['image/jpeg', 'image/png', 'image/webp'].includes(file.type)) {
        preview.src = URL.createObjectURL(file);
        preview.hidden = false;
    }
    if (current) current.hidden = !preview.hidden || removal?.checked;
}

document.addEventListener('change', (event) => {
    if (event.target.matches('[data-photo-input], [data-remove-photo]')) updatePhotoPreview(event.target.form);
});

document.addEventListener('equipment:editor-discard', (event) => {
    const photo = event.target.querySelector('[data-photo-preview]');
    if (photo?.src.startsWith('blob:')) URL.revokeObjectURL(photo.src);
});
