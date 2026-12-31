'use strict';
const byId = id => document.getElementById(id);
const copy = {
    en: {
        private: 'Private signing', title: 'Sign your agreement', loading: 'Checking your invitation…',
        ready: 'Review the agreement and check the details below before signing.', name: 'Type your full name to sign',
        paypal: 'Your PayPal email', sign: 'Sign agreement', personal: 'Individual Host Agreement',
        guild: 'Guild Cooperation Agreement', signer: 'Signer', party: 'Guild', user: 'ChatStar user ID', version: 'Agreement version',
        signed: 'Agreement signed. ChatStar will review your record before opening access.', reference: 'Signing reference:',
        already_signed: 'This agreement has already been signed.',
        invalid_link: 'This invitation is invalid or expired. Reopen the original email link or ask ChatStar for a new one.',
        agreement_changed: 'The agreement changed. Ask ChatStar to send a fresh invitation before signing.',
        application_changed: 'The application linked to this invitation changed. Contact ChatStar for help.',
        name_mismatch: 'Type your name as shown above. If the name is wrong, contact ChatStar.',
        paypal_required: 'Enter your valid PayPal email.', consent_required: 'Review the agreement and confirm your consent.',
        invalid_input: 'Check the information and try again.', unavailable: 'Signing is temporarily unavailable. Please try again later.',
        footer: 'Only use the private ChatStar link sent to you. Do not forward it to anyone else.'
    },
    zh: {
        private: '专属签约', title: '签署合作协议', loading: '正在检查签约邀请…',
        ready: '签署前，请阅读协议并核对下方信息。', name: '输入签署人全名', paypal: '本人 PayPal 收款邮箱',
        sign: '签署协议', personal: '个人主播合作协议', guild: '公会合作协议', signer: '签署人', party: '公会',
        user: 'ChatStar 用户 ID', version: '协议版本', signed: '签署完成。ChatStar 核对签署记录后将为你开通。',
        reference: '签署凭证编号：', already_signed: '这份协议已签署。',
        invalid_link: '邀请无效或已过期。请重新打开邮件里的链接，或联系 ChatStar 获取新链接。',
        agreement_changed: '协议已更新，请联系 ChatStar 获取新邀请。',
        application_changed: '邀请关联的申请信息已变化，请联系 ChatStar。',
        name_mismatch: '请输入上方所列的签署人姓名。姓名有误请联系 ChatStar。',
        paypal_required: '请输入有效的 PayPal 收款邮箱。', consent_required: '请阅读协议并确认同意。',
        invalid_input: '请核对填写的信息后重试。', unavailable: '签约服务暂时不可用，请稍后再试。',
        footer: '请使用 ChatStar 发给你的专属链接，不要转发给他人。'
    }
};
let language = navigator.language.toLowerCase().startsWith('zh') ? 'zh' : 'en';
const token = location.hash.slice(1);
if (location.hash || location.search) history.replaceState(null, '', location.pathname);
let record, reference, message = 'loading', isError = false;

function render() {
    const words = copy[language];
    document.documentElement.lang = language === 'zh' ? 'zh-CN' : 'en';
    document.querySelectorAll('[data-copy]').forEach(el => { el.textContent = words[el.dataset.copy]; });
    byId('language').textContent = language === 'en' ? '简体中文' : 'English';
    byId('message').textContent = words[message] || words.unavailable;
    byId('message').classList.toggle('error', isError);
    if (record) {
        byId('agreement-title').textContent = words[record.kind];
        const details = byId('details');
        const fields = [[words.signer, record.name], [words.version, record.version]];
        fields.unshift(record.kind === 'personal' ? [words.user, record.user_id] : [words.party, record.party]);
        details.replaceChildren();
        for (const [label, value] of fields) {
            const term = document.createElement('dt'), definition = document.createElement('dd');
            term.textContent = label;
            definition.textContent = value;
            details.append(term, definition);
        }
        byId('consent-text').textContent = record.consent[language];
    }
    if (reference) byId('reference').textContent = `${words.reference} ${reference}`;
}
function show(key, error = false) {
    message = key;
    isError = error;
    render();
    if (key !== 'already_signed') byId('message').focus();
}
function showError(key) {
    if (['already_signed', 'invalid_link', 'agreement_changed', 'application_changed'].includes(key)) {
        byId('agreement-step').hidden = true;
        record = null;
        byId('body').textContent = '';
    }
    show(key, key !== 'already_signed');
}
async function post(action, data = {}) {
    try {
        const result = await fetch(`/host-signing/${action}`, {
            method: 'POST', credentials: 'omit', cache: 'no-store',
            headers: {'Content-Type': 'application/json'}, body: JSON.stringify({token, ...data})
        });
        const body = await result.json();
        if (result.ok) return body;
        showError(body.detail);
    } catch (_) {
        showError('unavailable');
    }
    return null;
}
async function perform(button, operation) {
    button.disabled = true;
    try { await operation(); } finally { button.disabled = false; }
}
byId('language').addEventListener('click', () => {
    language = language === 'en' ? 'zh' : 'en';
    byId('agree').checked = false;
    render();
});
byId('accept').addEventListener('submit', event => {
    event.preventDefault();
    if (!record) return;
    perform(event.submitter, async () => {
        const result = await post('accept', {sha256: record.sha256, name: byId('name').value,
            paypal_email: record.kind === 'personal' ? byId('paypal').value : null, language, accepted: byId('agree').checked});
        if (!result) return;
        record = null;
        byId('accept').reset();
        byId('body').textContent = '';
        byId('agreement-step').hidden = true;
        reference = result.reference;
        byId('reference').hidden = false;
        show('signed');
    });
});
render();
if (!/^[A-Za-z0-9_-]{43}$/.test(token)) showError('invalid_link');
else post('status').then(result => {
    if (!result) return;
    if (result.status === 'signed') show('already_signed');
    else {
        record = result;
        byId('body').textContent = record.body;
        const personal = record.kind === 'personal';
        byId('paypal-row').hidden = !personal;
        byId('paypal').required = personal;
        byId('agreement-step').hidden = false;
        show('ready');
        byId('body').focus();
    }
});
