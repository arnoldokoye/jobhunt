# Try jobhunt on one application

Use Wi-Fi and give yourself about 20 minutes. Jobhunt opens and fills a real application for your review. **Jobhunt never submits it.**

## Install in one desktop app

**Claude Desktop.** Save the `jobhunt.mcpb` file you received. Open **Settings → Desktop app**, select **Manage** next to **Extensions**, then **Advanced settings → Install Extension…** and choose the file. In older versions, start at **Settings → Extensions**. Use the suggested jobhunt folder or pick a folder on your computer. Choose your existing résumé PDF, or leave the path blank and set it during profile setup. Claude Desktop manages Python and uv for this extension. Its first launch needs internet to set up the extension. [Claude installation help](https://support.claude.com/en/articles/10949351-getting-started-with-local-mcp-servers-on-claude-desktop)

**Codex desktop app.** Unzip the source archive you received and follow the [one-page Codex guide](CODEX_SETUP.md). It shows which commands to paste and where to open your first local Codex chat.

In a new chat, ask: **“Call jobhunt doctor and show me the result”**. It should tell you what is ready and how to fix anything missing.

## First run

1. **Set up your profile.** Ask “Use jobhunt to set up my profile one question at a time.” If setup is interrupted, ask to resume it. Review the import preview for your configured résumé PDF before confirming, then edit the suggested skills. Choose your target levels and whether to limit results to your listed locations, including Remote if you want it. Jobhunt saves your answers locally in a setup draft until you approve `profile.yaml`. Your chat provider can process answers you type here. You can say **skip** for GPA and demographics. Keep passwords, verification codes, and payment details out of the chat.
2. **Install your agent's Chrome extension.** Open the listing for [Claude in Chrome](https://chromewebstore.google.com/detail/claude/fcoeoabgfenejglbffodgkkbkcdhcgfn) or [ChatGPT for Chrome](https://chromewebstore.google.com/detail/chatgpt/hehggadaopoacecdllhhajmbjkdcmajg), click **Add to Chrome**, then sign in to the extension yourself. In Codex, select **@Chrome** to use your existing Chrome sign-ins. If your session cannot run the page guard, Jobhunt uses its separate Chromium fallback, which may need an approved one-time download.
3. **Find, rank, and open one job.** Try “Find jobs for my profile.” The search runs in the background and returns a run ID. Ask “How is the search going?” to see board progress and the top new matches when it finishes. Pick one posting and ask jobhunt to open it. Check that any posting marked possibly stale is still open.
4. **Tailor your résumé.** If you skipped the import during setup, ask “Import my resume from <path>” with a PDF, Word (.docx), or text file. Review the preview, including any text under **Unsorted**, then confirm the import. Ask “Tailor my resume for this posting”. Open and review the PDF before selecting it for upload. If PDF generation is unavailable, review the HTML draft. Text shown in chat can be processed by your chat provider.
5. **Fill one application and stop.** Pick an employer you trust and ask “Use jobhunt to fill this one real application and stop for my review.” The employer's form may receive the selected résumé when the browser attaches it. Use **Take control** in the Chrome banner or the Jobhunt review tab in Chromium. Check each answer and review the fields the agent left for you. Handle any login or verification challenge yourself. **Only submit manually if you actually want to apply.**
6. **Optional — Import connections.** Export your own `Connections.csv` from LinkedIn and ask “Use jobhunt to import LinkedIn connections from <local path>.” Give only the path. Check the import and queue-match counts, and keep the CSV on your computer. [Export instructions](README.md#track-outreach)

## Send feedback

Use the [10-question feedback form](FEEDBACK_FORM.md). Report where you got stuck, what you expected to see, and anything that felt unsafe. Include field labels and describe wrong answers without giving your actual answers. Remove personal details before sharing screenshots or copied messages. Keep your profile, résumé, and application screenshots private.
