'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync('creator-studio-mobile.html', 'utf8');
const index = fs.readFileSync('index.html', 'utf8');

assert.match(html, /<meta name="viewport" content="width=device-width,initial-scale=1/);
assert.match(html, /id="media-status"/);
assert.match(html, /id="generate-image"/);
assert.match(html, /id="generate-video"/);
assert.ok(html.includes('/api/creator/videos'));
assert.match(html, /id="operator-login-form"/);
assert.ok(html.includes('/api/creator/status'));
assert.doesNotMatch(html, /Image generation will be connected in a later phase/);
assert.match(html, /localStorage/);
assert.match(html, /min="18"/);
assert.match(html, /id="char-consent"/);
assert.match(html, /id="character-3d-renderer"/);
assert.ok(html.includes('ara3d@0.22.0/dist/embed.js'));
assert.ok(html.includes('function updateAraCharacterRenderer()'));
assert.ok(html.includes('ageYears:Math.min(90'));
assert.match(html, /data-load-character/);
assert.match(html, /function loadCharacterIntoEditor\(/);
assert.match(html, /function resetCharacterEditor\(/);
assert.match(html, /UPDATE CHARACTER/);
assert.match(html, /Profile loaded\. Confirm permission again before updating\./);
assert.match(html, /el\.value=el\.defaultValue/);
assert.match(html, /id="adult-confirm"/);
assert.match(html, /CORELESS HOME/);
assert.match(index, /href="creator-studio-mobile\.html"[^>]*>AI CREATOR<\/a>/);

const inlineScripts = [...html.matchAll(/<script(?:\s[^>]*)?>([\s\S]*?)<\/script>/gi)]
  .map(match => match[1])
  .filter(script => script.trim().length > 0);

assert.equal(inlineScripts.length, 1, 'mobile studio should have one inline application script');
for (const script of inlineScripts) new vm.Script(script, { filename: 'creator-studio-mobile.inline.js' });

assert.doesNotMatch(html, /<script[^>]+src=["']https?:\/\//i, 'mobile page must not load remote executable scripts');
console.log('Creator Studio mobile interface, adult-character guardrails, local library, navigation link, and inline JavaScript syntax passed.');

assert.match(html, /id="brief-character"/);
assert.match(html, /function selectedCharacter\(\)/);
assert.match(html, /REUSABLE CHARACTER IDENTITY/);
assert.match(html, /preserve this same fictional adult character across generated images and movie frames/);
assert.ok(html.includes("prompt:currentPrompt()"));

assert.match(html, /refreshCharacterSelector\(\);notify\('Character profile saved\.'/);
assert.match(html, /refreshCharacterSelector\(\);notify\('Character profile updated\.'/);

assert.match(html, /id="save-character-model"/);
assert.match(html, /id="character-model-status"/);
assert.match(html, /var glb=araElement\.character\.glb/);
assert.ok(html.includes("/api/creator/characters/"));
assert.match(html, /The editor has unsaved changes/);
assert.match(html, /OPEN \/ SAVE 3D MODEL/);

assert.match(html, /id="save-character-model"/);
assert.match(html, /id="character-model-status"/);
assert.match(html, /var glb=araElement\.character\.glb/);
assert.ok(html.includes("/api/creator/characters/"));
assert.match(html, /The editor has unsaved changes/);
assert.match(html, /OPEN \/ SAVE 3D MODEL/);
