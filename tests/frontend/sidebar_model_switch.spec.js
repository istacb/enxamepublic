// @ts-check
const { test, expect } = require('@playwright/test');

test.describe('Sidebar Model Switch', () => {
  test.beforeEach(async ({ page }) => {
    // Navega para a aplicação Enxame
    await page.goto('http://localhost:7765');
    await page.waitForTimeout(2000);
  });

  test('deve exibir lista de modelos na sidebar', async ({ page }) => {
    // Verifica se a sidebar está visível
    await expect(page.locator('#sidebar')).toBeVisible();

    // Verifica se há a seção MODELOS
    const modelSection = page.locator('#model-list');
    await expect(modelSection).toBeVisible();

    // Verifica se há pelo menos um modelo listado
    const modelItems = page.locator('.model-item');
    await expect(modelItems.first()).toBeVisible();
  });

  test('deve permitir mudar o modelo via sidebar', async ({ page }) => {
    const modelSection = page.locator('#model-list');
    await expect(modelSection).toBeVisible();

    // Pega o primeiro modelo não-embedding
    const firstModel = page.locator('.model-item:not(.embedding)').first();
    await expect(firstModel).toBeVisible();

    const modelName = await firstModel.locator('.model-name').textContent();

    // Clica no modelo
    await firstModel.click();

    // Verifica se aparece mensagem de confirmação no chat
    await page.waitForTimeout(1000);
    const chatMessages = page.locator('.msg');
    await expect(chatMessages.last()).toContainText(`Modelo alterado para: ${modelName.trim()}`);
  });

  test('não deve permitir selecionar modelo de embedding', async ({ page }) => {
    const embeddingModel = page.locator('.model-item.embedding').first();
    if ((await embeddingModel.count()) > 0) {
      // Modelos de embedding devem estar desabilitados (cursor: default)
      await expect(embeddingModel).toHaveCSS('cursor', 'default');
    }
  });

  test('deve mostrar badge "ativo" no modelo selecionado', async ({ page }) => {
    const modelSection = page.locator('#model-list');
    await expect(modelSection).toBeVisible();

    const firstModel = page.locator('.model-item:not(.embedding)').first();
    await expect(firstModel).toBeVisible();

    await firstModel.click();
    await page.waitForTimeout(1000);

    // Verifica se o modelo agora tem a classe "active"
    await expect(firstModel).toHaveClass(/active/);

    // Verifica se existe o badge "ativo"
    await expect(page.locator('.model-active-badge')).toHaveText('ativo');
  });
});
