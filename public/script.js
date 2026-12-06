let editor;
let originalCode = "";
let authHeader = "";

// --- Toast System ---
function showToast(message, type = "success") {
    const container = document.getElementById('toast-container');
    const toast = document.createElement('div');
    toast.className = `toast ${type}`;
    
    const icon = type === "success" ? "fa-circle-check" : "fa-circle-exclamation";
    
    toast.innerHTML = `<i class="fa-solid ${icon}"></i> <span>${message}</span>`;
    container.appendChild(toast);

    setTimeout(() => toast.classList.add('show'), 10);

    setTimeout(() => {
        toast.classList.remove('show');
        setTimeout(() => toast.remove(), 300);
    }, 3000);
}

// --- Login System ---
function login() {
    const pass = document.getElementById('password').value;
    if (!pass) return showToast("Please enter a password", "error");
    
    authHeader = "Bearer " + pass;
    document.getElementById('loginSection').classList.add('hidden');
    document.getElementById('dashboardSection').style.display = 'block';
    
    // Initialize Monaco Editor with custom light theme
    require.config({ paths: { 'vs': 'https://cdnjs.cloudflare.com/ajax/libs/monaco-editor/0.45.0/min/vs' }});
    require(['vs/editor/editor.main'], function() {
        
        monaco.editor.defineTheme('brushed-metal-light', {
            base: 'vs',
            inherit: true,
            rules: [],
            colors: { 
                'editor.background': '#F9FAFB', 
                'editor.lineHighlightBackground': '#F3F4F6'
            }
        });

        editor = monaco.editor.create(document.getElementById('editor'), {
            value: "// Authenticating and fetching code from GitHub...\n",
            language: 'rust',
            theme: 'brushed-metal-light',
            automaticLayout: true,
            fontFamily: "'Consolas', 'Courier New', monospace",
            fontSize: 14,
            minimap: { enabled: false },
            padding: { top: 15 }
        });
        fetchCode();
    });
}

// --- API Calls ---
async function fetchCode() {
    try {
        const res = await fetch('/api/code', { headers: { 'Authorization': authHeader }});
        if (!res.ok) throw new Error("Authentication failed");
        
        const data = await res.json();
        if (data.content) {
            editor.setValue(data.content);
            originalCode = data.content;
            showToast("Code loaded from GitHub");
        }
    } catch (err) {
        showToast("Failed to load code. Check password.", "error");
        editor.setValue("// Error loading code. Please refresh and try again.");
    }
}

async function pushToGitHub() {
    const newCode = editor.getValue();
    if (newCode === originalCode) return showToast("No changes made.", "error");

    const btn = document.getElementById('btnPushCode');
    btn.innerHTML = `<i class="fa-solid fa-spinner fa-spin"></i> Pushing...`;
    btn.disabled = true;

    try {
        const res = await fetch('/api/code', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'Authorization': authHeader },
            body: JSON.stringify({ code: newCode })
        });
        
        if (res.ok) {
            showToast("Success! Render is deploying your bot.");
            originalCode = newCode;
        } else {
            throw new Error();
        }
    } catch (err) {
        showToast("Failed to push code.", "error");
    } finally {
        btn.innerHTML = `<i class="fa-brands fa-github"></i> Push to GitHub & Deploy`;
        btn.disabled = false;
    }
}

async function updateProfile() {
    const name = document.getElementById('botName').value;
    const pfpFile = document.getElementById('botPfp').files[0];
    
    if (!name && !pfpFile) return showToast("Enter a name or select an image.", "error");

    const btn = document.getElementById('btnUpdateProfile');
    btn.innerHTML = `<i class="fa-solid fa-spinner fa-spin"></i> Saving...`;
    btn.disabled = true;

    const formData = new FormData();
    if (name) formData.append('name', name);
    if (pfpFile) formData.append('pfp', pfpFile);

    try {
        const res = await fetch('/api/profile', {
            method: 'POST',
            headers: { 'Authorization': authHeader },
            body: formData
        });

        if (res.ok) {
            showToast("Discord profile updated successfully!");
            document.getElementById('botName').value = "";
            document.getElementById('botPfp').value = "";
            document.getElementById('fileName').innerText = "Choose an image...";
        } else {
            throw new Error();
        }
    } catch (err) {
        showToast("Failed to update profile. Check Discord token.", "error");
    } finally {
        btn.innerHTML = `<i class="fa-solid fa-floppy-disk"></i> Save Profile`;
        btn.disabled = false;
    }
}
