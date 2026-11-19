---
name: setup
description: Check local jobhunt setup, guide the profile interview, and install Chromium when requested.
disable-model-invocation: true
---

Call the jobhunt `doctor` tool when asked to check setup. Use `check_browser_setup` for the Chrome checks alone. Explain failed checks in plain English using the tool's fixes. For the person's agent, show the official Chrome Web Store link and tell them to click **Add to Chrome**, then sign in to the extension themselves. Local file detection cannot verify the extension's sign-in or connection.

Call `setup_profile` to start or continue the local profile interview. Show only its next question, wait for the person's answer, and pass that answer or skip back to the tool. Preserve the person's words and choices. Explain that the profile file stays on the computer and chat answers can be processed by the chat provider. When the tool asks to save, wait for the person's confirmation before saving.

Accept “skip” for GPA and demographic questions and move on without guessing anything. Never ask for passwords, verification codes, or payment details. Ask for paths when setting up local résumé files. Keep any existing profile changes deliberate and confirmed by the person.

If the person needs the fallback and Chromium is missing, explain that it needs a one-time internet download. Ask the person if they want to start it. Tell them when the download starts, request progress if the client supports it, and report the tool's result. The `setup_browser` tool and `jobhunt setup-browser` command install Chromium for the guarded fallback. Jobhunt never submits an application.
