(() => {
    "use strict";

    function showToast(title, message, variant = "success") {
        const container = document.getElementById("svToastContainer");
        if (!container || typeof bootstrap === "undefined") return;

        const iconMap = {
            success: "bi-check-circle-fill text-success",
            danger: "bi-exclamation-octagon-fill text-danger",
            warning: "bi-exclamation-triangle-fill text-warning",
            info: "bi-info-circle-fill text-primary",
        };
        const iconClass = iconMap[variant] || iconMap.info;

        const toastEl = document.createElement("div");
        toastEl.className = "toast border-0 shadow-lg";
        toastEl.setAttribute("role", "alert");
        toastEl.setAttribute("aria-live", "assertive");
        toastEl.setAttribute("aria-atomic", "true");

        const header = document.createElement("div");
        header.className = "toast-header bg-white";

        const icon = document.createElement("i");
        icon.className = `bi ${iconClass} me-2`;

        const strong = document.createElement("strong");
        strong.className = "me-auto";
        strong.textContent = title;

        const time = document.createElement("small");
        time.className = "text-muted";
        time.textContent = "Just now";

        const closeBtn = document.createElement("button");
        closeBtn.type = "button";
        closeBtn.className = "btn-close";
        closeBtn.setAttribute("data-bs-dismiss", "toast");
        closeBtn.setAttribute("aria-label", "Close");

        header.append(icon, strong, time, closeBtn);

        const body = document.createElement("div");
        body.className = "toast-body bg-white text-secondary";
        body.textContent = message;

        toastEl.append(header, body);
        container.appendChild(toastEl);

        const toast = new bootstrap.Toast(toastEl, { delay: 3800 });
        toast.show();
        toastEl.addEventListener("hidden.bs.toast", () => toastEl.remove());
    }

    function formatCurrency(value) {
        const num = Number(value) || 0;
        return num.toLocaleString("en-US", {
            style: "currency",
            currency: "USD",
            minimumFractionDigits: 2,
            maximumFractionDigits: 2,
        });
    }

    async function copyText(text, label = "Value") {
        try {
            await navigator.clipboard.writeText(text);
            showToast("Copied", `${label} copied to clipboard.`, "info");
        } catch {
            showToast("Copy Ready", `${label}: ${text}`, "info");
        }
    }

    function exportTableToCSV(tableId, filename) {
        const table = document.getElementById(tableId);
        if (!table) return;

        const rows = Array.from(table.querySelectorAll("tr")).filter(
            (row) => row.style.display !== "none"
        );
        const csvLines = rows.map((row) => {
            const cells = Array.from(row.querySelectorAll("th, td")).filter(
                (cell) => !cell.dataset.csvIgnore
            );
            return cells
                .map((cell) => {
                    let clean = cell.innerText.replace(/\s+/g, " ").trim();
                    if (/^[=+\-@\t\r]/.test(clean)) {
                        clean = `'${clean}`;
                    }
                    clean = clean.replace(/"/g, '""');
                    return `"${clean}"`;
                })
                .join(",");
        });

        const blob = new Blob([csvLines.join("\n")], { type: "text/csv;charset=utf-8;" });
        const url = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = url;
        link.download = filename;
        document.body.appendChild(link);
        link.click();
        link.remove();
        URL.revokeObjectURL(url);
        showToast("Export Complete", `Downloaded ${filename}.`, "success");
    }

    function initPasswordToggles() {
        document.querySelectorAll("[data-toggle-password]").forEach((btn) => {
            btn.addEventListener("click", () => {
                const input = document.getElementById(btn.dataset.togglePassword);
                if (!input) return;
                const isPassword = input.type === "password";
                input.type = isPassword ? "text" : "password";
                const icon = btn.querySelector("i");
                if (icon) {
                    icon.className = isPassword ? "bi bi-eye-slash" : "bi bi-eye";
                }
            });
        });
    }

    function initCopyButtons() {
        document.querySelectorAll("[data-copy-text]").forEach((btn) => {
            btn.addEventListener("click", () => {
                copyText(btn.dataset.copyText, btn.dataset.copyLabel || "Link");
            });
        });
    }

    function initAutoSubmitSelects() {
        document.querySelectorAll('select[data-auto-submit="true"]').forEach((sel) => {
            sel.addEventListener("change", () => {
                if (sel.form) {
                    sel.form.submit();
                }
            });
        });
    }

    function hoistModalsToBody() {
        document.querySelectorAll(".modal").forEach((modalEl) => {
            if (modalEl.parentElement !== document.body) {
                document.body.appendChild(modalEl);
            }
        });
    }

    function showLoading() {
        const overlay = document.getElementById("spLoadingOverlay");
        if (overlay) {
            overlay.classList.remove("d-none");
            overlay.setAttribute("aria-hidden", "false");
        }
    }

    function hideLoading() {
        const overlay = document.getElementById("spLoadingOverlay");
        if (overlay) {
            overlay.classList.add("d-none");
            overlay.setAttribute("aria-hidden", "true");
        }
    }

    function unlockSubmittingForms() {
        document.querySelectorAll("form").forEach((form) => {
            delete form.dataset.submitting;
            form.querySelectorAll('button[type="submit"], input[type="submit"]').forEach((btn) => {
                btn.disabled = false;
                if (btn.dataset.origHtml) {
                    btn.innerHTML = btn.dataset.origHtml;
                    delete btn.dataset.origHtml;
                }
            });
        });
    }

    function lockSubmittingForm(form, submitter) {
        form.dataset.submitting = "true";
        const buttons = form.querySelectorAll('button[type="submit"], input[type="submit"]');
        buttons.forEach((btn) => {
            if (btn.tagName === "BUTTON" && !btn.dataset.origHtml) {
                btn.dataset.origHtml = btn.innerHTML;
            }
            if (submitter && btn === submitter && btn.tagName === "BUTTON" && !btn.classList.contains("btn-link")) {
                btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1" aria-hidden="true"></span>Processing...';
            }
            btn.disabled = true;
        });
    }

    window.SharePay = {
        showToast,
        showLoading,
        hideLoading,
        formatCurrency,
        copyText,
        exportTableToCSV,
    };

    window.addEventListener("pageshow", () => {
        hideLoading();
        unlockSubmittingForms();
    });

    document.addEventListener("DOMContentLoaded", () => {
        hideLoading();
        unlockSubmittingForms();
        hoistModalsToBody();
        initPasswordToggles();
        initCopyButtons();
        initAutoSubmitSelects();
        document.querySelectorAll("form").forEach((form) => {
            form.addEventListener("submit", (event) => {
                if (form.dataset.submitting === "true") {
                    event.preventDefault();
                    event.stopImmediatePropagation();
                    return;
                }
                if (form.classList.contains("needs-validation") && form.checkValidity && !form.checkValidity()) {
                    event.preventDefault();
                    event.stopPropagation();
                    form.classList.add("was-validated");
                    return;
                }
                const submitter = event.submitter || null;
                // Defer lock/loading until any custom submit listener decides whether to preventDefault.
                if ((form.method || "").toLowerCase() === "post") {
                    setTimeout(() => {
                        if (!event.defaultPrevented && (!form.checkValidity || form.checkValidity())) {
                            lockSubmittingForm(form, submitter);
                            showLoading();
                        }
                    }, 0);
                }
            });
        });
    });
})();
