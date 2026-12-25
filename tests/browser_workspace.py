"""Optional Chromium integration checks: python -m tests.browser_workspace."""

from pathlib import Path
import os
import tempfile
import threading
import unittest

from playwright.sync_api import sync_playwright

from gloss.server import AppContext, GlossHTTPServer


class Workspace(unittest.TestCase):
    def setUp(self):
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        app = AppContext(data_dir=data.name, db_path=Path(data.name) / 'gloss.db', enable_scheduler=False)
        self.addCleanup(app.close)
        server = GlossHTTPServer(('127.0.0.1', 0), app, quiet=True)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        pw = sync_playwright().start()
        self.addCleanup(pw.stop)
        browser = pw.chromium.launch()
        self.addCleanup(browser.close)
        self.page = page = browser.new_page(viewport={'width': 1366, 'height': 900})
        self.errors = []
        page.on('pageerror', lambda exc: self.errors.append(str(exc)))
        page.set_default_timeout(3500)
        page.goto('http://127.0.0.1:%d/' % server.server_port)
        page.locator('#key-prompt-skip-btn').click()
        page.locator('.section-card').first.wait_for()

    def tearDown(self):
        self.assertEqual(self.errors, [])

    def capture(self, name):
        if path := os.getenv('GLOSS_SCREENSHOTS'):
            self.page.screenshot(path=Path(path) / (name + '.png'))

    def test_nested_folds(self):
        page = self.page
        section = page.locator('.section-card').first
        para = section.locator('.paragraph-card').first
        part = para.locator('.part-card').first
        draft = part.locator('[data-field="part-draft"]')
        sibling = para.locator('.part-card').nth(1)
        self.assertEqual(section.locator('[aria-expanded][data-fold="section"]').count(), 1)
        toggles = [node.locator(f'[data-fold="{level}"]').first for node, level in
                   [(section, 'section'), (para, 'paragraph'), (part, 'part')]]
        self.assertLess(toggles[0].bounding_box()['x'], toggles[1].bounding_box()['x'])
        self.assertLess(toggles[1].bounding_box()['x'], toggles[2].bounding_box()['x'])
        draft.fill('The relation is invariant under a change of coordinates.')
        toggles[2].press('Space')
        self.assertTrue(draft.is_hidden())
        self.assertTrue(sibling.is_visible())
        toggles[1].click()
        self.assertTrue(sibling.is_hidden())
        self.assertTrue(section.locator('.paragraph-card').nth(1).is_visible())
        toggles[0].click()
        self.assertTrue(para.is_hidden())
        self.assertTrue(page.locator('.section-card').nth(1).is_visible())
        for control in toggles:
            self.assertEqual(control.get_attribute('aria-expanded'), 'false')
        toggles[0].click()
        self.assertTrue(para.is_visible())
        self.assertTrue(part.is_hidden())
        toggles[1].press('Enter')
        self.assertTrue(draft.is_hidden())
        self.assertTrue(sibling.is_visible())
        toggles[0].click()
        page.locator('[data-scroll-part]').first.click()
        self.assertTrue(draft.is_visible())
        self.assertTrue(draft.evaluate('d => d === document.activeElement'))
        self.assertEqual(draft.input_value(), 'The relation is invariant under a change of coordinates.')
        page.wait_for_function('document.querySelector("#autosave-indicator").textContent === "Saved"')
        page.reload()
        page.locator('#key-prompt-skip-btn').click()
        self.assertEqual(draft.input_value(), 'The relation is invariant under a change of coordinates.')

    def test_focus_advances_into_another_folded_paragraph(self):
        page = self.page
        buttons = page.locator('[data-scroll-part]')
        page.locator('[data-fold="paragraph"]').nth(1).click()
        buttons.nth(2).click()
        page.keyboard.press('Alt+f')
        page.keyboard.press('Alt+ArrowDown')
        self.assertEqual(page.locator('.part-card.focus-target').get_attribute('data-part-id'),
                         buttons.nth(3).get_attribute('data-scroll-part'))
        self.assertTrue(page.locator('.focus-target .part-draft-textarea').is_visible())
        page.keyboard.press('Escape')
        self.assertTrue(page.locator('.paper-title-input').is_visible())

    def test_jump_from_manuscript_reveals_outline_and_keeps_other_folds(self):
        page = self.page
        folds = page.locator('[data-fold="section"]')
        folds.nth(1).click()
        folds.first.click()
        page.locator('#gloss-menu-btn').click()
        page.locator('[data-view-mode="manuscript"]').click()
        page.locator('[data-scroll-part]').first.click()
        self.assertTrue(page.locator('.part-draft-textarea').first.is_visible())
        self.assertEqual(folds.nth(1).get_attribute('aria-expanded'), 'false')

    def test_more_tools_export_and_rail(self):
        page = self.page
        page.locator('#gloss-menu-btn').click()
        page.locator('#paper-properties summary').click()
        page.locator('[data-field="paper-author"]').fill('A new author')
        page.locator('[data-field="paper-thesis"]').fill('Test thesis')
        with page.expect_download() as download:
            page.locator('#export-json-btn').click()
        data = download.value.path().read_text(encoding='utf-8')
        self.assertIn('A new author', data)
        self.assertIn('Test thesis', data)
        page.locator('.part-card summary').first.click()
        self.assertTrue(page.locator('[data-action="split-part"]').first.is_visible())
        toggle = page.locator('[data-fold="section"]').first
        circle = toggle.locator('svg').bounding_box()
        page.mouse.click(circle['x'] + circle['width']/2, circle['y'] + 75)
        self.assertEqual(toggle.get_attribute('aria-expanded'), 'false')
        page.locator('#gloss-menu-btn').click()
        page.locator('#gloss-menu [data-action="add-section"]').click()
        page.locator('.section-card').nth(3).wait_for()
        self.assertEqual(toggle.get_attribute('aria-expanded'), 'false')
        page.locator('[data-scroll-section]').first.click()
        self.assertEqual(toggle.get_attribute('aria-expanded'), 'true')

    def test_desktop_close_flushes_last_edit(self):
        p = self.page
        # Stand in only for the native message transport, not the save or database.
        p.add_init_script('''
          window.nativeMessages = [];
          window.chrome ??= {};
          window.chrome.webview = new EventTarget();
          window.chrome.webview.postMessage = data => window.nativeMessages.push(data);
        ''')
        p.reload()
        p.locator('#key-prompt-skip-btn').wait_for()
        self.assertNotIn('0600', p.locator('#modal-card').inner_text())
        p.locator('#key-prompt-skip-btn').click()
        def close(attempt):
            p.evaluate("id => window.chrome.webview.dispatchEvent(new MessageEvent('message', "
                       "{data:'gloss:close:' + id}))", attempt)
        draft = p.locator('.part-draft-textarea').first
        draft.fill('Last words before closing')
        close(1)
        p.wait_for_function('window.nativeMessages.length > 0')
        self.assertEqual(p.evaluate('window.nativeMessages'), ['gloss:1:saved'])
        p.reload()
        p.locator('#key-prompt-skip-btn').click()
        self.assertEqual(draft.input_value(), 'Last words before closing')
        p.route('**/api/parts/*', lambda route: route.abort())
        draft.fill('Unwritten text')
        p.locator('[data-field="paper-title"]').fill('A successful change to a different field')
        close(2)
        p.wait_for_function('window.nativeMessages.length > 0')
        self.assertEqual(p.evaluate('window.nativeMessages'), ['gloss:2:unsaved'])
        p.unroute('**/api/parts/*')
        draft.fill('A good save now')
        close(3)
        p.wait_for_function('window.nativeMessages.length === 2')
        self.assertEqual(p.evaluate('window.nativeMessages.at(-1)'), 'gloss:3:saved')

    def test_title_save_is_independent_of_paper_list_refresh(self):
        p = self.page
        p.add_init_script('''
          window.chrome ??= {};
          window.chrome.webview = new EventTarget();
          window.chrome.webview.postMessage = data => { window.closeReply = data; };
        ''')
        p.reload()
        p.locator('#key-prompt-skip-btn').click()
        p.route('**/api/papers', lambda route: route.abort())
        p.locator('.paper-title-input').fill('Renamed locally')
        p.evaluate("window.chrome.webview.dispatchEvent(new MessageEvent('message', {data:'gloss:close:5'}))")
        p.wait_for_function('window.closeReply')
        self.assertEqual(p.request.get(p.url + 'api/papers/1').json()['title'], 'Renamed locally')
        self.assertEqual(p.evaluate('window.closeReply'), 'gloss:5:saved')
        self.assertEqual(p.locator('#paper-select option:checked').text_content(), 'Renamed locally')

    def test_coaching_cannot_resubmit_an_old_draft(self):
        page = self.page
        with page.expect_request('**/coach/stream') as req:
            page.locator('.part-draft-textarea').first.fill('A sentence with punctuation.')
        # Only autosave writes prose; a late AI request must not overwrite an edit.
        self.assertNotIn('draft_text', req.value.post_data_json)

    def test_paper_change_keeps_failed_edit_until_it_saves(self):
        p = self.page
        p.locator('#gloss-menu-btn').click()
        p.locator('#duplicate-paper-btn').click()
        p.wait_for_function('document.querySelector("#paper-select").value === "2"')
        draft = p.locator('.part-draft-textarea').first
        p.route('**/api/parts/*', lambda route: route.abort())
        draft.fill('Still recoverable')
        p.locator('#gloss-menu-btn').click()
        p.locator('#paper-select').select_option('1')
        p.wait_for_function('document.querySelector("#autosave-indicator").textContent === "Save error"')
        self.assertEqual(p.locator('#paper-select').input_value(), '2')
        self.assertEqual(draft.input_value(), 'Still recoverable')
        p.unroute('**/api/parts/*')
        draft.fill('Recovered and saved')
        p.locator('#gloss-menu-btn').click()
        p.locator('#paper-select').select_option('1')
        p.wait_for_function('!document.querySelector(".paper-title-input").value.includes("(Copy)")')
        self.assertEqual(p.locator('#autosave-indicator').inner_text(), 'Saved')
        p.locator('#gloss-menu-btn').click()
        p.locator('#paper-select').select_option('2')
        p.wait_for_function('document.querySelector(".part-draft-textarea").value === "Recovered and saved"')

    def test_failed_switch_can_explicitly_discard_after_cancel(self):
        p = self.page
        p.locator('#gloss-menu-btn').click()
        p.locator('#duplicate-paper-btn').click()
        p.wait_for_function('document.querySelector("#paper-select").value === "2"')
        p.route('**/api/parts/*', lambda route: route.abort())
        p.locator('.part-draft-textarea').first.fill('An edit that cannot be saved')
        p.locator('#gloss-menu-btn').click()
        prompts = []
        def discard(dialog):
            prompts.append(dialog.message)
            dialog.accept()
        p.once('dialog', discard)
        p.locator('#paper-select').select_option('1')
        p.wait_for_function('!document.querySelector(".paper-title-input").value.includes("(Copy)")')
        self.assertTrue(prompts)
        self.assertEqual(p.locator('#autosave-indicator').inner_text(), 'Saved')

    def test_quote_during_switch_keeps_editor_on_failure_or_success(self):
        p = self.page
        p.locator('#gloss-menu-btn').click()
        p.locator('#duplicate-paper-btn').click()
        p.wait_for_function('document.querySelector("#paper-select").value === "2"')
        for fail in (False, True):
            with self.subTest(fail=fail):
                held = []
                p.route('**/api/papers/1', lambda route: held.append(route))
                if fail:
                    p.route('**/api/parts/*', lambda route: route.abort())
                p.locator('#gloss-menu-btn').click()
                with p.expect_request('**/api/papers/1'):
                    p.locator('#paper-select').select_option('1')
                p.evaluate("""async () => {
                    const editor = await import('/static/js/editor.js');
                    editor.insertQuoteIntoActivePart('A quotation inserted while the next paper loads');
                    await (await import('/static/js/state.js')).flushPendingAutosaves();
                }""")
                held[0].continue_()
                p.wait_for_function('''document.querySelector('#paper-select').value === '1' ||
                    document.querySelector('#toast-container').textContent.includes('continued editing')''')
                self.assertEqual(p.locator('#paper-select').input_value(), '2')
                self.assertIn('A quotation inserted', p.locator('.part-draft-textarea').first.input_value())
                p.unroute('**/api/papers/1')
                p.locator('#toast-container').evaluate('node => node.replaceChildren()')

    def test_edit_during_same_paper_refresh_preserves_text_and_new_section(self):
        p = self.page
        held = []
        p.route('**/api/papers/1', lambda route: held.append(route), times=1)
        p.locator('#gloss-menu-btn').click()
        with p.expect_request('**/api/papers/1'):
            p.locator('#gloss-menu [data-action="add-section"]').click()
        draft = p.locator('.part-draft-textarea').first
        draft.fill('Newer than the original response')
        held[0].continue_()
        p.locator('#gloss-menu-btn').focus()
        p.wait_for_function('''document.querySelectorAll('.section-card').length === 4 ||
            document.querySelector('#toast-container').textContent.includes('continued editing')''')
        self.assertEqual(p.locator('.section-card').count(), 4)
        self.assertEqual(draft.input_value(), 'Newer than the original response')
        p.reload()
        p.locator('#key-prompt-skip-btn').click()
        self.assertEqual(draft.input_value(), 'Newer than the original response')

    def test_move_cancel_after_tools_close_restores_visible_focus(self):
        p = self.page
        tools = p.locator('.part-card summary').first
        tools.click()
        p.locator('[data-action="toggle-move-part-panel"]').first.click()
        tools.click()
        p.locator('[data-action="close-move-part-panel"]').first.click()
        self.assertTrue(tools.evaluate('el => document.activeElement === el'))

    def test_command_dropdown(self):
        page = self.page
        self.capture('editor')
        self.assertTrue(page.locator('#new-paper-btn').is_hidden())
        self.assertEqual(page.evaluate('getComputedStyle(document.documentElement).colorScheme'), 'dark')
        more = page.get_by_role('button', name='Gloss menu', exact=True)
        more.press('Enter')
        self.capture('menu')
        self.assertEqual(more.get_attribute('aria-expanded'), 'true')
        for key in ('paper-select', 'new-paper', 'duplicate-paper', 'import-outline', 'parse-outline',
                    'load-sample', 'export-md', 'export-tex', 'export-json', 'toggle-focus',
                    'open-diagnostics', 'toggle-library', 'run-sweep', 'api-key-status', 'open-settings'):
            selector = '#paper-select' if key == 'paper-select' else f'#{key}-btn'
            self.assertTrue(page.locator('#gloss-menu ' + selector).is_visible(), key)
        page.keyboard.press('Escape')
        self.assertEqual(more.get_attribute('aria-expanded'), 'false')
        self.assertTrue(more.evaluate('el => document.activeElement === el'))
        more.click()
        page.locator('#outline-pane').click(position={'x': 4, 'y': 4})
        self.assertTrue(page.locator('#gloss-menu').is_hidden())
        more.click()
        page.locator('#open-settings-btn').click()
        page.locator('#modal-card').wait_for()
        self.assertTrue(page.locator('#gloss-menu').is_hidden())
        page.keyboard.press('Escape')
        self.assertTrue(more.evaluate('el => document.activeElement === el'))
        more.click()
        page.locator('[data-view-mode="split"]').click()
        self.assertTrue(page.locator('#manuscript-pane').is_visible())
        self.assertTrue(page.locator('#gloss-menu').is_hidden())
        page.locator('#sweep-preview-btn').click()
        popup = page.locator('#sweep-preview-popover')
        bounds = popup.bounding_box()
        self.assertGreaterEqual(bounds['y'], 0)
        self.assertLessEqual(bounds['y'] + bounds['height'], 900)
        page.keyboard.press('Escape')
        self.assertTrue(popup.is_hidden())


if __name__ == '__main__':
    unittest.main()
