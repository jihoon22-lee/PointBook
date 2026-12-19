"""월간 입력 및 팀 관리의 브라우저 경계. 합성 데이터만 사용한다."""

from conftest import BASE_URL, login, wait_until
from test_z_review_choices import confirm_seed, upload


def wait_saved(page):
    wait_until(
        page, "() => document.getElementById('draft-status').textContent.includes('저장 완료')"
    )


def test_multiline_money_recheck_error_target_and_filter_do_not_move_rows(page):
    login(page)
    upload(
        page,
        "2122-01",
        '합성팀\t검수일\t\t100\t9101\t49009101\n합성팀\t검수이\t\t"12\n34"\t9102\t49009102\n합성팀\t검수삼\t\t300\t9103\t49009103',
    )
    field = page.locator('textarea[name="amount_1"]')
    assert field.input_value() == "12\n34"
    with page.expect_response(lambda r: r.url.endswith("/monthly/review")) as reviewed:
        page.click("#review-again")
    assert reviewed.value.status == 400 and field.input_value() == "12\n34"
    assert reviewed.value.request.headers["content-type"].startswith("multipart/form-data")
    assert not page.input_value("#review-token")
    page.evaluate("""() => {
      window.moves=0;
      new MutationObserver(changes=>changes.forEach(c=>window.moves+=c.addedNodes.length+c.removedNodes.length))
          .observe(document.querySelector('#rows tbody'),{childList:true});
    }""")
    page.select_option("#row-filter", "errors")
    assert page.locator("#rows tbody tr:visible").count() == 1
    page.select_option("#row-filter", "all")
    assert page.evaluate("window.moves") == 0
    original = page.input_value('[name="row_id_1"]')
    page.locator("#rows .row-del").first.click()
    page.locator('.review-error-link[data-error-field="amount_1"]').click()
    assert page.evaluate("document.activeElement.closest('tr').dataset.rowId") == original
    assert page.evaluate("document.activeElement.name") == "amount_0"
    page.fill('[name="amount_0"]', "1234")
    page.click("#review-again")
    wait_until(page, "() => !!document.getElementById('review-token').value")
    assert page.input_value('[name="amount_0"]') == "1,234"


def test_server_reset_is_reflected_in_carry_input_and_progress(page):
    login(page)
    upload(page, "2122-02", "합성팀\t대상변경\t\t50\t9110\t49009110")
    page.fill('[name="carry_0"]', "77")
    page.fill('[name="point_no_0"]', "49009111")
    wait_saved(page)
    assert page.input_value('[name="carry_0"]') == ""
    assert "다시 입력" in page.inner_text("#draft-status")
    assert page.get_attribute('[name="carry_0"]', "data-carry-state") == "missing"
    assert page.locator(".confirm-monthly").is_disabled()
    page.reload()
    assert page.input_value('[name="carry_0"]') == ""
    assert "77" in page.inner_text("#preserved-absent-carries")
    # 서버 저장은 끝났지만 응답이 도착하기 전에 다른 칸을 바꾸거나 이월을 재입력한다.
    for name, reentered in [("합성변경갑", ""), ("합성변경을", "888")]:
        # 새로고침으로 이전 페이지의 지연 설정도 사라지므로 매 회 새 응답을 잡는다.
        page.evaluate("""() => {
            const send=window.fetch;
            window.fetch=async function(url,opts) {
              const response=await send(url,opts);
              if (url!=='/drafts/save'||!window.holdNextSave) return response;
              window.holdNextSave=false;
              return new Promise(resolve=>{window.resume=()=>{window.resume=null;resolve(response)}});
            };
        }""")
        page.fill('[name="carry_0"]', "777")
        wait_saved(page)
        version = int(page.input_value('[name="draft_version"]'))
        page.evaluate("window.holdNextSave = true")
        page.fill('[name="name_0"]', name)
        wait_until(page, "()=>!!window.resume")
        page.fill('[name="team_0"]', name + "팀")
        if reentered:
            page.fill('[name="carry_0"]', reentered)
        page.evaluate("window.resume()")
        wait_until(
            page, "v=>Number(document.querySelector('[name=draft_version]').value)>=v+2", version
        )
        assert page.input_value('[name="carry_0"]') == reentered
        page.reload()
        assert page.input_value('[name="team_0"]') == name + "팀"
        assert page.input_value('[name="carry_0"]') == reentered


def test_approval_cannot_submit_a_changed_carry_while_save_is_pending(page):
    login(page)
    upload(page, "2122-03", "합성팀\t승인대기\t\t100\t9121\t49009121")
    page.evaluate("""() => {
      const send=window.fetch;
      window.fetch=function(url, opts) {
        if (url !== '/drafts/save') return send(url,opts);
        return new Promise(resolve=>{window.resumeSave=()=>resolve(send(url,opts))});
      };
      const form=document.querySelector('#review-form');
      form.querySelectorAll('[name^="deactivated_carry_"]').forEach(i=>i.value="0");
      const input=form.querySelector('[name="carry_0"]');
      input.value='11';
      input.dispatchEvent(new Event('input',{bubbles:true}));
      const ack=form.querySelector('[name="ack_warnings"]');
      if(ack) ack.checked=true;
    }""")
    submitted = []
    page.on(
        "request",
        lambda request: (
            submitted.append(request.url) if request.url.endswith("/monthly/confirm") else None
        ),
    )
    page.click(".confirm-monthly")
    wait_until(page, "() => !!window.resumeSave")
    assert page.evaluate("document.getElementById('review-form').inert")
    assert page.locator(".confirm-monthly").is_disabled()
    # 키보드·터치 잠금을 거치지 않는 프로그램 변경도 승인값과 대조해야 한다.
    page.evaluate("""() => {
      document.querySelector('[name="carry_0"]').value='99';
      window.resumeSave();
    }""")
    wait_until(page, "() => !document.getElementById('review-form').inert")
    assert not submitted
    assert "확정하지 않았습니다" in page.inner_text("#confirm-message")
    assert page.input_value('[name="carry_0"]') == "99"
    assert not page.input_value("#review-token")


def test_batched_choices_resume_then_submit_once_and_candidate_only_keeps_token(page):
    login(page)
    seed = "초기합성팀\t일괄갑\t소방장\t100\t9151\t49009151\n초기합성팀\t일괄을\t소방장\t200\t9152\t49009152"
    upload(page, "2122-04", seed)
    confirm_seed(page)
    upload(page, "2122-05", seed.replace("초기합성팀", "변경합성팀").replace("소방장", "소방사"))
    page.check("#collect-choices")
    for button in page.locator(
        'button[value$=":team:current"],button[value$=":grade:incoming"]'
    ).all():
        button.click()
    assert "4건" in page.inner_text("#choice-count")
    wait_saved(page)
    page.reload()
    assert page.is_checked("#collect-choices")
    assert page.locator(".profile-choice.is-staged").count() == 4
    assert page.input_value('[name="team_0"]') == "변경합성팀"
    actions = []
    page.on(
        "request",
        lambda request: (
            actions.append(request.url) if request.url.endswith("/monthly/choose") else None
        ),
    )
    page.click("#apply-choices")
    wait_until(page, "() => !!document.getElementById('review-token').value")
    assert len(actions) == 1
    assert page.input_value('[name="team_0"]') == "초기합성팀"
    assert page.input_value('[name="grade_1"]') == "소방사"
    token = page.input_value("#review-token")
    page.locator(".person-link-editor > summary").first.click()
    page.select_option('[name="link_person_0"]', index=1)
    assert page.input_value("#review-token") == token


def test_stale_team_change_cannot_overwrite_color_or_remove_team(page):
    login(page)
    page.goto(f"{BASE_URL}/teams")
    page.fill('input[name="name"]', "버전합성팀")
    page.click('button:has-text("추가")')
    row = page.locator("tr", has_text="버전합성팀")
    other = page.context.new_page()
    other.on("dialog", lambda dialog: dialog.accept())
    try:
        other.goto(f"{BASE_URL}/teams")
        stale = other.locator("tr", has_text="버전합성팀")

        def set_color(tab, item, color):
            with tab.expect_response(lambda r: r.url.endswith("/color")) as response:
                item.locator('input[name="color"]').evaluate(
                    """(el,c)=>{el.value=c;el.dispatchEvent(new Event('change',{bubbles:true}));}""",
                    color,
                )
            return response.value.status

        for color in ("#112233", "#334455"):
            assert set_color(page, row, color) == 200
            wait_until(
                page, "c=>[...document.querySelectorAll('code')].some(n=>n.textContent===c)", color
            )
        assert set_color(other, stale, "#556677") == 409
        other.wait_for_selector('.team-color-status:has-text("다시 불러와")')
        with other.expect_response(lambda r: r.url.endswith("/delete")) as response:
            stale.locator('button:has-text("삭제")').click()
        assert response.value.status == 409
        page.reload()
        assert row.locator("code").inner_text() == "#334455"
    finally:
        other.close()


def test_large_review_keeps_headers_keyboard_and_all_rows_on_mobile(page):
    login(page)
    rows = ["팀\t이름\t계급\t충전액\t개인번호\t포인트번호\t이월잔액"]
    for i in range(160):
        value = "" if i == 159 else "7"
        rows.append(f"모바일팀\t합성대원{i:03d}\t소방위\t100\t{i + 5000}\t4901{i:04d}\t{value}")
    upload(page, "2122-06", "\n".join(rows))
    assert page.locator("#rows tbody tr").count() == 160
    # 앞선 월에서 넘어온 비재직 이월도 '다음 미입력'에 포함되므로 0원을 직접 입력한다.
    page.locator('input[name^="deactivated_carry_"]:not([type="hidden"])').evaluate_all(
        """inputs=>inputs.forEach(input=>{
            input.value='0'; input.dispatchEvent(new Event('input',{bubbles:true}));
        })"""
    )
    assert page.locator('[data-carry-state="missing"]').count() == 1
    for width in (1280, 390):
        page.set_viewport_size({"width": width, "height": 790})
        for focus in (False, True):
            page.locator("#focus-input").set_checked(focus)
            page.click("#next-missing")
            wait_until(page, "()=>document.activeElement.name==='carry_159'")
            wait_until(
                page,
                """() => {
                const table=document.querySelector('#rows'), input=document.activeElement;
                const rect=input.getBoundingClientRect(),wrap=table.closest('.table-wrap').getBoundingClientRect();
                const name=input.closest('tr').cells[0].getBoundingClientRect();
                const header=table.tHead.rows[0].cells[5].getBoundingClientRect();
                const cell=input.closest('td').getBoundingClientRect();
                return rect.width>50 && rect.top>0 && rect.bottom<innerHeight &&
                  rect.left>=name.right-1 && rect.right<=wrap.right+1 &&
                  Math.abs(header.left-cell.left)<1 && Math.abs(header.width-cell.width)<1 &&
                  document.documentElement.scrollWidth<=innerWidth;
            }""",
            )
    page.select_option("#row-filter", "missing")
    assert page.locator("#rows tbody tr:visible").count() == 1
    page.fill('[name="carry_159"]', "5")
    with page.expect_response(lambda r: r.url.endswith("/monthly/review")) as result:
        page.click("#review-again")
    assert result.value.status == 303
    assert result.value.request.headers["content-type"].startswith(
        "application/x-www-form-urlencoded"
    )
    page.wait_for_selector("#rows")
    assert page.input_value('[name="carry_0"]') == "7"
    assert page.input_value('[name="carry_159"]') == "5"
    assert page.locator("#rows tbody tr").count() == 160
