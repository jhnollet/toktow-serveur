// TOKTOW CRM — JavaScript global

// ---- Auto-refresh frise si nécessaire ----
document.addEventListener('DOMContentLoaded', function () {
    // Dupliquer la frise pour boucle infinie
    const friseText = document.querySelector('.frise-text');
    if (friseText) {
        friseText.innerHTML = friseText.innerHTML + friseText.innerHTML;
    }

    // Confirmation avant fermeture avec formulaire rempli
    const forms = document.querySelectorAll('form.confirm-leave');
    forms.forEach(function (form) {
        let dirty = false;
        form.querySelectorAll('input, select, textarea').forEach(function (input) {
            input.addEventListener('change', function () { dirty = true; });
        });
        window.addEventListener('beforeunload', function (e) {
            if (dirty) {
                e.preventDefault();
                e.returnValue = '';
            }
        });
        form.addEventListener('submit', function () { dirty = false; });
    });

    // Auto-hide alerts après 5 secondes
    document.querySelectorAll('.alert').forEach(function (el) {
        setTimeout(function () {
            el.style.transition = 'opacity 0.5s';
            el.style.opacity = '0';
            setTimeout(function () { el.remove(); }, 500);
        }, 5000);
    });
});

// ---- Utilitaires ----
function showLoading(btn) {
    btn.disabled = true;
    btn.dataset.originalText = btn.textContent;
    btn.textContent = '⏳ Chargement...';
}

function hideLoading(btn) {
    btn.disabled = false;
    btn.textContent = btn.dataset.originalText || btn.textContent;
}

// ---- Copie dans le presse-papier ----
function copyToClipboard(text) {
    if (navigator.clipboard) {
        navigator.clipboard.writeText(text).then(function () {
            showToast('Copié !');
        });
    }
}

// ---- Toast notification ----
function showToast(msg, type) {
    type = type || 'ok';
    const toast = document.createElement('div');
    toast.className = 'toast toast-' + type;
    toast.textContent = msg;
    toast.style.cssText = 'position:fixed;bottom:20px;right:20px;padding:12px 20px;border-radius:8px;font-weight:700;z-index:9999;box-shadow:0 4px 12px rgba(0,0,0,0.2);';
    if (type === 'ok') {
        toast.style.background = '#d4edda';
        toast.style.color = '#155724';
    } else {
        toast.style.background = '#f8d7da';
        toast.style.color = '#721c24';
    }
    document.body.appendChild(toast);
    setTimeout(function () {
        toast.style.transition = 'opacity 0.5s';
        toast.style.opacity = '0';
        setTimeout(function () { toast.remove(); }, 500);
    }, 3000);
}
