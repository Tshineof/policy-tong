import { expect, test } from '@playwright/test';

const S1_CONTENT = [
  '甲区物业费事项仅受理家庭名下的甲区自住住房，家庭包括本人及配偶。',
  '无未结清专项贷款可以申请。有未结清专项贷款时，提取后家庭余额足够偿还三期也可申请。',
  '每户每年可办理一次，仅选择一套住房。',
  '甲区物业费事项通过演示入口 A 办理。',
].join('\n');

const Q02 = '我在甲区租房，房东和我没有家庭关系，物业费我自己交，能按物业费提吗？';

test.describe('Section 0 Three-Consultation Mainline & E08/E13 E2E', () => {
  test('pre-publish insufficient -> admin ingest/verify/approve/publish -> post-publish cites & highlights S1 para 1 -> withdraw -> old citation 410 & 3rd consult insufficient (3 distinct request_ids)', async ({
    page,
    context,
  }) => {
    const consultRequestIds: string[] = [];
    page.on('request', (req) => {
      if (req.url().includes('/api/v1/consultations/stream') && req.method() === 'POST') {
        try {
          const body = req.postDataJSON() as { request_id?: string };
          if (body?.request_id) consultRequestIds.push(body.request_id);
        } catch {
          // ignore
        }
      }
    });

    // ==================== CONSULTATION #1 (Pre-publish) ====================
    await page.goto('/');
    await expect(page.getByTestId('demo-banner')).toContainText('模拟测试');
    await page.getByTestId('region-select').selectOption('TEST_A');

    await page.getByTestId('consult-input').fill(Q02);
    await page.getByTestId('consult-send-btn').click();

    await expect(page.getByTestId('answer-card-insufficient')).toBeVisible();
    await expect(page.getByTestId('answer-summary')).toContainText('未查到');

    // ==================== ADMIN INGEST -> VERIFY -> ANALYZE -> APPROVE -> PUBLISH ====================
    const adminPage = await context.newPage();
    await adminPage.goto('/admin/login');
    await adminPage.getByTestId('admin-login-input').fill('admin');
    await adminPage.getByTestId('admin-password-input').fill('Admin123456!');
    await adminPage.getByTestId('admin-login-submit').click();
    await expect(adminPage).toHaveURL(/\/admin\/reviews/);

    // Upload S1 text file
    await adminPage.getByTestId('intake-region').selectOption('TEST_A');
    await adminPage.getByTestId('intake-matter').selectOption('property_fee');
    await adminPage.getByTestId('intake-title').fill('【模拟测试】甲区物业费提取规定（E2E）');
    await adminPage.getByTestId('intake-publisher').fill('模拟甲区住房公积金管理中心');
    await adminPage
      .getByTestId('intake-origin-url')
      .fill('https://gjj.hainan.gov.cn/mock/s1-e2e.txt');
    await adminPage.getByTestId('intake-file-input').setInputFiles({
      name: 's1-e2e.txt',
      mimeType: 'text/plain',
      buffer: Buffer.from(S1_CONTENT, 'utf-8'),
    });
    await adminPage.getByTestId('intake-submit').click();

    // Wait for worker to parse & show verify button
    await expect(adminPage.getByTestId('btn-verify-source').first()).toBeVisible({
      timeout: 20_000,
    });
    await adminPage.getByTestId('btn-verify-source').first().click();
    await expect(adminPage.getByTestId('btn-create-analyze-revision').first()).toBeVisible({
      timeout: 15_000,
    });
    await adminPage.getByTestId('btn-create-analyze-revision').first().click();

    await expect(adminPage).toHaveURL(/\/admin\/reviews\/[0-9a-f-]+/);
    // Wait for LangGraph dual-model analysis to finish (state becomes in_review)
    await expect(adminPage.getByTestId('rev-state-badge')).toContainText('in_review', {
      timeout: 25_000,
    });
    await expect(adminPage.getByTestId('admin-claim-card').first()).toBeVisible();

    // Verify validity dates & save
    await adminPage.getByTestId('input-valid-from').fill('2030-01-01');
    await adminPage.getByTestId('checkbox-validity-verified').check();
    await adminPage.getByTestId('btn-save-dates').click();
    await expect(adminPage.getByTestId('review-action-msg')).toContainText('已保存');

    // Batch approve uncontested claims -> triggers index build
    await adminPage.getByTestId('btn-batch-approve').click();
    await expect(adminPage.getByTestId('rev-state-badge')).toContainText('索引:ready', {
      timeout: 25_000,
    });

    // Publish revision
    await adminPage.getByTestId('btn-publish-revision').click();
    await expect(adminPage.getByTestId('rev-state-badge')).toContainText('published', {
      timeout: 15_000,
    });

    // ==================== CONSULTATION #2 (Post-publish) ====================
    await page.getByTestId('btn-new-consult').click();
    await page.getByTestId('consult-input').fill(Q02);
    await page.getByTestId('consult-send-btn').click();

    await expect(page.getByTestId('answer-card-answer')).toBeVisible({ timeout: 20_000 });
    await expect(page.getByTestId('citation-chip-1')).toBeVisible();
    await page.getByTestId('citation-chip-1').click();

    await expect(page.getByTestId('evidence-reader')).toBeVisible();
    await expect(page.getByTestId('evidence-highlight')).toContainText(
      '甲区物业费事项仅受理家庭名下的甲区自住住房，家庭包括本人及配偶。',
    );

    // ==================== E08: NARROW SCREEN (<1060px) DRAWER CLICK + ESCAPE ====================
    const narrowPage = await context.newPage();
    await narrowPage.setViewportSize({ width: 900, height: 800 });
    await narrowPage.goto('/');
    await narrowPage.getByTestId('region-select').selectOption('TEST_A');
    await narrowPage.getByTestId('consult-input').fill(Q02);
    await narrowPage.getByTestId('consult-send-btn').click();
    await expect(narrowPage.getByTestId('answer-card-answer')).toBeVisible({ timeout: 20_000 });
    // Narrow screen must NOT auto-open drawer before explicit citation click
    await expect(narrowPage.getByTestId('evidence-drawer')).toHaveCount(0);
    await narrowPage.getByTestId('citation-chip-1').click();
    await expect(narrowPage.getByTestId('evidence-drawer')).toBeVisible({ timeout: 15_000 });
    await expect(narrowPage.getByTestId('evidence-highlight')).toContainText(
      '甲区物业费事项仅受理家庭名下的甲区自住住房，家庭包括本人及配偶。',
    );
    await narrowPage.keyboard.press('Escape');
    await expect(narrowPage.getByTestId('evidence-drawer')).toHaveCount(0);
    await narrowPage.close();

    // ==================== ADMIN WITHDRAWS S1 ====================
    await adminPage.getByTestId('input-withdraw-reason').fill('演练撤回测试：发现旧版口径待核实');
    await adminPage.getByTestId('btn-withdraw-revision').click();
    await expect(adminPage.getByTestId('rev-state-badge')).toContainText('withdrawn', {
      timeout: 15_000,
    });

    // Old citation re-checked after reload/refocus shows withdrawn (410)
    await page.getByTestId('close-evidence-reader').click();
    await page.getByTestId('citation-chip-1').click();
    await expect(page.getByTestId('evidence-withdrawn')).toBeVisible({ timeout: 15_000 });

    // ==================== CONSULTATION #3 (Post-withdraw, new consult) ====================
    await page.getByTestId('btn-new-consult').click();
    await page.getByTestId('consult-input').fill(Q02);
    await page.getByTestId('consult-send-btn').click();

    await expect(page.getByTestId('answer-card-insufficient')).toBeVisible({ timeout: 20_000 });

    // Verify 3 distinct request_ids were used across the 3 consultations
    expect(consultRequestIds).toHaveLength(3);
    expect(new Set(consultRequestIds).size).toBe(3);

    await adminPage.close();
  });

  test('SPA deep-link /policies loads and survives hard reload', async ({
    page,
  }) => {
    await page.setViewportSize({ width: 900, height: 800 });
    await page.goto('/policies');
    await expect(page.getByTestId('policy-search-input')).toBeVisible();
    // Refresh deep link keeps page working cleanly
    await page.reload();
    await expect(page.getByTestId('policy-search-input')).toBeVisible();
  });
});
