import { expect, test, type Page } from '@playwright/test';

interface MockState {
  vendors: Array<Record<string, unknown>>;
  contracts: Array<Record<string, unknown>>;
  contractDetails: Record<string, Record<string, unknown>>;
  playbooks: Array<Record<string, unknown>>;
  budgets: Array<Record<string, unknown>>;
  quotes: Array<Record<string, unknown>>;
  orders: Array<Record<string, unknown>>;
  approvals: Array<Record<string, unknown>>;
  auditLogs: Array<Record<string, unknown>>;
}

function createInitialState(): MockState {
  const vendors = [
    {
      id: 'v-1',
      name: 'Obsidian Cloud Infrastructure',
      category: 'Cloud & Infrastructure',
      tier: 'strategic',
      status: 'active',
      primary_contact_name: 'Elena Vance',
      primary_contact_email: 'elena.vance@obsidiancloud.example',
      annual_spend: 320000,
      risk_score: 18,
      payment_terms_days: 45,
      notes: 'Primary Kubernetes & observability cloud platform.',
      created_at: '2026-11-01T00:00:00Z',
      updated_at: '2026-11-01T00:00:00Z',
    },
    {
      id: 'v-2',
      name: 'Meridian RevOps CRM',
      category: 'SaaS Applications',
      tier: 'preferred',
      status: 'under_review',
      primary_contact_name: 'Marcus Sterling',
      primary_contact_email: 'm.sterling@meridianrev.example',
      annual_spend: 144000,
      risk_score: 64,
      payment_terms_days: 15,
      notes: 'Flagged for 9% uplift and 90-day auto-renew.',
      created_at: '2026-11-01T00:00:00Z',
      updated_at: '2026-11-01T00:00:00Z',
    },
  ];

  const contracts = [
    {
      id: 'c-1',
      vendor_id: 'v-2',
      vendor_name: 'Meridian RevOps CRM',
      title: 'Meridian RevOps Enterprise MSA',
      contract_type: 'MSA',
      effective_date: '2026-01-01',
      expiration_date: '2027-01-01',
      annual_value: 144000,
      raw_text: 'Fees increase 9% annually. Auto-renews unless 90 days written notice.',
      status: 'redline_required',
      risk_score: 76,
      risk_level: 'critical',
      comparison_summary: 'Critical playbook deviations in price_uplift and auto_renewal.',
      llm_provider_used: 'mock',
      pii_redacted: true,
      last_compared_at: '2026-12-01T10:00:00Z',
      created_at: '2026-12-01T10:00:00Z',
    },
    {
      id: 'c-2',
      vendor_id: 'v-1',
      vendor_name: 'Obsidian Cloud Infrastructure',
      title: 'Obsidian Cloud Master Services Agreement',
      contract_type: 'MSA',
      effective_date: '2026-01-01',
      expiration_date: '2028-01-01',
      annual_value: 320000,
      raw_text: 'Annual uplift capped at 3%. Net 45 payment terms. Liability cap 12 months fees.',
      status: 'approved',
      risk_score: 18,
      risk_level: 'low',
      comparison_summary: 'Aligned with preferred commercial playbook baseline.',
      llm_provider_used: 'mock',
      pii_redacted: true,
      last_compared_at: '2026-12-01T10:00:00Z',
      created_at: '2026-12-01T10:00:00Z',
    },
  ];

  const contractDetails: Record<string, Record<string, unknown>> = {
    'c-1': {
      ...contracts[0],
      findings: [
        {
          id: 'f-1',
          contract_id: 'c-1',
          clause_type: 'price_uplift',
          status: 'deviation',
          severity: 'critical',
          vendor_excerpt: 'Fees increase 9% annually upon renewal.',
          playbook_position: 'Cap annual price uplift at <= 5%.',
          redline_suggestion: 'Reduce annual renewal uplift cap from 9.0% down to 5.0%.',
          deviation_score: 78,
          created_at: '2026-12-01T10:00:00Z',
        },
      ],
    },
    'c-2': {
      ...contracts[1],
      findings: [
        {
          id: 'f-2',
          contract_id: 'c-2',
          clause_type: 'price_uplift',
          status: 'aligned',
          severity: 'low',
          vendor_excerpt: 'Annual uplift capped at 3%.',
          playbook_position: 'Cap annual price uplift at <= 5%.',
          redline_suggestion: 'No redline needed.',
          deviation_score: 10,
          created_at: '2026-12-01T10:00:00Z',
        },
      ],
    },
  };

  const playbooks = [
    {
      id: 'pb-1',
      name: 'Annual Price Uplift Cap',
      clause_type: 'price_uplift',
      preferred_position: 'Cap annual uplift at <= 5% or CPI.',
      fallback_position: 'Max 7% with 2-year rate lock.',
      severity: 'critical',
      is_active: true,
      created_at: '2026-11-01T00:00:00Z',
    },
  ];

  const budgets = [
    {
      id: 'b-1',
      cost_center_code: 'CC-ENG-101',
      department: 'Platform Engineering',
      fiscal_year: 2026,
      annual_budget: 500000,
      committed_amount: 140000,
      remaining_budget: 360000,
      owner_name: 'Evelyn Shaw',
      created_at: '2026-11-01T00:00:00Z',
    },
  ];

  const quotes = [
    {
      id: 'q-1',
      vendor_id: 'v-1',
      vendor_name: 'Obsidian Cloud Infrastructure',
      quote_number: 'QT-2026-101',
      currency: 'USD',
      valid_until: '2027-06-30',
      total_amount: 17250,
      line_items_json: [
        {
          sku_code: 'CLD-K8S-NODE',
          description: 'Dedicated Kubernetes Compute Node Pack',
          quantity: 5,
          unit_price: 3450,
          line_total: 17250,
        },
      ],
      created_at: '2026-12-01T00:00:00Z',
    },
  ];

  const orders = [
    {
      id: 'po-1',
      po_number: 'PO-2026-1001',
      vendor_id: 'v-1',
      vendor_name: 'Obsidian Cloud Infrastructure',
      quote_id: 'q-1',
      cost_center_code: 'CC-ENG-101',
      requester_name: 'Nadia Patel',
      currency: 'USD',
      total_amount: 17250,
      line_items_json: quotes[0].line_items_json,
      status: 'pending_approval',
      validation_status: 'pass',
      validation_issues_json: [],
      required_approver_role: 'finance_director',
      approval_request_id: 'a-1',
      ai_risk_summary: 'Matches quote QT-2026-101 and cost-center budget headroom.',
      created_at: '2026-12-01T10:00:00Z',
      updated_at: '2026-12-01T10:00:00Z',
    },
  ];

  const approvals = [
    {
      id: 'a-1',
      entity_type: 'purchase_order',
      entity_id: 'po-1',
      action_type: 'approve_po',
      title: 'PO Approval: PO-2026-1001 (Obsidian Cloud Infrastructure)',
      summary: 'Approve Q1 compute expansion ($17,250.00, >= $10k HITL gate).',
      required_role: 'finance_director',
      amount_impact: 17250,
      status: 'pending',
      requested_by: 'Nadia Patel',
      decided_by: null,
      decision_notes: '',
      payload_json: { po_number: 'PO-2026-1001' },
      created_at: '2026-12-01T10:00:00Z',
      decided_at: null,
    },
  ];

  const auditLogs = [
    {
      id: 'log-1',
      sequence_num: 1,
      actor: 'Nadia Patel',
      action: 'approval.requested',
      entity_type: 'purchase_order',
      entity_id: 'po-1',
      summary: 'Approval requested (finance_director): PO Approval: PO-2026-1001',
      metadata_json: { amount_impact: 17250 },
      prev_hash: '0'.repeat(64),
      entry_hash: 'a'.repeat(64),
      created_at: '2026-12-01T10:00:00Z',
    },
  ];

  return {
    vendors,
    contracts,
    contractDetails,
    playbooks,
    budgets,
    quotes,
    orders,
    approvals,
    auditLogs,
  };
}

async function installMockApi(page: Page, state: MockState): Promise<void> {
  await page.route('**/api/v1/**', async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const path = url.pathname;
    const method = req.method().toUpperCase();

    const json = (body: unknown, status = 200) =>
      route.fulfill({
        status,
        contentType: 'application/json',
        body: JSON.stringify(body),
      });

    if (path === '/api/v1/health') {
      return json({
        status: 'ok',
        service: 'ai-procurement-manager',
        app_name: 'AI Procurement & Vendor Manager',
        version: '1.1.0',
        environment: 'test',
        llm_provider: 'mock',
        database: 'ok',
        pii_redaction_enabled: true,
      });
    }

    if (path === '/api/v1/dashboard/summary') {
      const pendingCount = state.approvals.filter((a) => a.status === 'pending').length;
      return json({
        total_vendors: state.vendors.length,
        total_annual_spend: 464000,
        active_contracts: state.contracts.length,
        high_risk_contracts: 1,
        avg_contract_risk_score: 47,
        benchmarks_count: 12,
        open_pos_count: state.orders.length,
        blocked_pos_count: 0,
        pending_approvals_count: pendingCount,
        urgent_renewals_count: 2,
        estimated_savings_opportunity: 42500,
        spend_by_category: [
          { category: 'Cloud & Infrastructure', annual_spend: 320000, vendor_count: 1 },
          { category: 'SaaS Applications', annual_spend: 144000, vendor_count: 1 },
        ],
        urgent_renewals: [],
        recent_audit_logs: state.auditLogs,
      });
    }

    if (path === '/api/v1/vendors' && method === 'GET') {
      return json(state.vendors);
    }

    if (path === '/api/v1/contracts' && method === 'GET') {
      return json(state.contracts);
    }

    if (path === '/api/v1/contracts/playbooks' && method === 'GET') {
      return json(state.playbooks);
    }

    if (path === '/api/v1/contracts/compare-pair' && method === 'POST') {
      return json({
        left_contract: state.contracts[0],
        right_contract: state.contracts[1],
        risk_delta: 58,
        recommendation:
          'Obsidian Cloud Master Services Agreement has 58 points lower risk; adopt its 3% uplift cap as negotiation anchor.',
        clause_diffs: [
          {
            clause_type: 'price_uplift',
            left_status: 'deviation',
            right_status: 'aligned',
            left_excerpt: 'Fees increase 9% annually upon renewal.',
            right_excerpt: 'Annual uplift capped at 3%.',
            delta_summary: 'Left contract carries +6% annual uplift exposure vs baseline.',
          },
        ],
      });
    }

    const contractDetailMatch = path.match(/^\/api\/v1\/contracts\/([^/]+)$/);
    if (contractDetailMatch && method === 'GET') {
      const id = contractDetailMatch[1];
      return json(state.contractDetails[id] || state.contractDetails['c-1']);
    }

    if (path === '/api/v1/purchasing/budgets' && method === 'GET') {
      return json(state.budgets);
    }

    if (path === '/api/v1/purchasing/quotes' && method === 'GET') {
      return json(state.quotes);
    }

    if (path === '/api/v1/purchasing/orders' && method === 'GET') {
      return json(state.orders);
    }

    if (path === '/api/v1/purchasing/orders' && method === 'POST') {
      const body = req.postDataJSON() as Record<string, unknown>;
      const lineItems = (body.line_items as Array<Record<string, unknown>>) || [];
      const totalAmount = lineItems.reduce(
        (sum, item) => sum + Number(item.line_total || 0),
        0
      );
      const created = {
        id: `po-${state.orders.length + 1}`,
        po_number: String(body.po_number || 'PO-2026-2099'),
        vendor_id: String(body.vendor_id || 'v-1'),
        vendor_name: 'Obsidian Cloud Infrastructure',
        quote_id: body.quote_id ?? null,
        cost_center_code: String(body.cost_center_code || 'CC-ENG-101'),
        requester_name: String(body.requester_name || 'Jordan Ellis'),
        currency: 'USD',
        total_amount: totalAmount,
        line_items_json: lineItems,
        status: 'validated',
        validation_status: 'pass',
        validation_issues_json: [],
        required_approver_role: totalAmount >= 10000 ? 'finance_director' : 'procurement_manager',
        approval_request_id: null,
        ai_risk_summary: 'Quote reconciliation and budget headroom checks passed.',
        created_at: '2026-12-27T12:00:00Z',
        updated_at: '2026-12-27T12:00:00Z',
      };
      state.orders.unshift(created);
      return json(created, 201);
    }

    const submitMatch = path.match(/^\/api\/v1\/purchasing\/orders\/([^/]+)\/submit$/);
    if (submitMatch && method === 'POST') {
      const poId = submitMatch[1];
      const body = req.postDataJSON() as Record<string, unknown>;
      const po = state.orders.find((item) => item.id === poId);
      const approvalId = `a-${state.approvals.length + 1}`;
      if (po) {
        po.status = 'pending_approval';
        po.approval_request_id = approvalId;
      }
      const approval = {
        id: approvalId,
        entity_type: 'purchase_order',
        entity_id: poId,
        action_type: 'approve_po',
        title: `PO Approval: ${po?.po_number ?? poId} (${po?.vendor_name ?? 'Vendor'})`,
        summary: `Approve ${po?.po_number ?? poId} totaling $${Number(po?.total_amount ?? 0).toLocaleString()}.`,
        required_role: String(po?.required_approver_role ?? 'finance_director'),
        amount_impact: Number(po?.total_amount ?? 0),
        status: 'pending',
        requested_by: String(body.requested_by || 'Jordan Ellis'),
        decided_by: null,
        decision_notes: '',
        payload_json: { po_number: po?.po_number },
        created_at: '2026-12-27T12:05:00Z',
        decided_at: null,
      };
      state.approvals.unshift(approval);
      return json(
        {
          approval_id: approval.id,
          status: approval.status,
          required_role: approval.required_role,
        },
        201
      );
    }

    if (path === '/api/v1/governance/approvals' && method === 'GET') {
      const statusParam = url.searchParams.get('status');
      const filtered = statusParam
        ? state.approvals.filter((a) => a.status === statusParam)
        : state.approvals;
      return json(filtered);
    }

    const decideMatch = path.match(/^\/api\/v1\/governance\/approvals\/([^/]+)\/decide$/);
    if (decideMatch && method === 'POST') {
      const approvalId = decideMatch[1];
      const body = req.postDataJSON() as Record<string, unknown>;
      const item = state.approvals.find((a) => a.id === approvalId);
      if (!item) {
        return json({ detail: 'Approval not found' }, 404);
      }
      item.status = String(body.decision);
      item.decided_by = String(body.decided_by);
      item.decision_notes = String(body.decision_notes || '');
      item.decided_at = '2026-12-27T12:10:00Z';
      state.auditLogs.unshift({
        id: `log-${state.auditLogs.length + 1}`,
        sequence_num: state.auditLogs.length + 1,
        actor: String(body.decided_by),
        action: `approval.${body.decision}`,
        entity_type: item.entity_type,
        entity_id: item.entity_id,
        summary: `${String(body.decision).toUpperCase()} '${item.title}'`,
        metadata_json: { approval_id: approvalId },
        prev_hash: 'a'.repeat(64),
        entry_hash: 'b'.repeat(64),
        created_at: '2026-12-27T12:10:00Z',
      });
      return json(item);
    }

    if (path === '/api/v1/governance/audit-logs' && method === 'GET') {
      return json(state.auditLogs);
    }

    if (path === '/api/v1/governance/audit-logs/verify' && method === 'GET') {
      return json({
        valid: true,
        total_entries: state.auditLogs.length,
        latest_hash: 'b'.repeat(64),
        broken_at_sequence: null,
      });
    }

    return json([]);
  });
}

test.describe('AI Procurement & Vendor Manager E2E', () => {
  test('renders overview dashboard telemetry and navigates workspaces', async ({ page }) => {
    const state = createInitialState();
    await installMockApi(page, state);

    await page.goto('/');

    await expect(
      page.getByRole('heading', { name: 'AI Procurement & Vendor Manager' })
    ).toBeVisible();
    await expect(page.getByText('API Healthy (mock)')).toBeVisible();
    await expect(page.getByText('Cloud PII Redaction On')).toBeVisible();
    await expect(page.getByText('$464,000')).toBeVisible();
    await expect(page.getByText('Pending HITL Approvals')).toBeVisible();
  });

  test('runs side-by-side contract diff against playbook deviations', async ({ page }) => {
    const state = createInitialState();
    await installMockApi(page, state);

    await page.goto('/');
    await page.getByRole('button', { name: 'Contracts', exact: true }).click();

    await expect(
      page.getByRole('heading', { name: 'Contract Comparison & Playbook Diffing' })
    ).toBeVisible();
    await expect(page.getByText('Meridian RevOps Enterprise MSA').first()).toBeVisible();
    await expect(
      page.getByText('Reduce annual renewal uplift cap from 9.0% down to 5.0%.')
    ).toBeVisible();

    await page.getByRole('button', { name: 'Side-by-Side Diff' }).click();
    await page.getByRole('button', { name: 'Run Side-by-Side Diff' }).click();

    await expect(
      page.getByText(/Obsidian Cloud Master Services Agreement has 58 points lower risk/i)
    ).toBeVisible();
    await expect(
      page.getByText('Left contract carries +6% annual uplift exposure vs baseline.')
    ).toBeVisible();
  });

  test('executes quote-to-PO validation and HITL approval gate with audit verification', async ({
    page,
  }) => {
    const state = createInitialState();
    await installMockApi(page, state);

    await page.goto('/');

    // 1. Navigate to PO Validation and create a quote-linked high-value PO
    await page.getByRole('button', { name: 'PO Validation' }).click();
    await expect(
      page.getByRole('heading', { name: 'PO Validation & Budget Controls' })
    ).toBeVisible();

    await page.getByRole('button', { name: 'Create & Validate PO' }).click();
    await page.getByLabel('Reference Quote (Optional)').selectOption('q-1');
    await page.getByRole('button', { name: 'Create & Run Rule Checks' }).click();

    await expect(page.getByText('Validated PO-2026-1099: PASS.')).toBeVisible();
    await expect(
      page.getByText('All line-item arithmetic, quote, budget, and benchmark checks passed.')
    ).toBeVisible();

    // 2. Submit validated PO to HITL approval queue
    await page.getByRole('button', { name: 'Submit for Approval' }).click();
    await expect(page.getByText('Submitted for Finance Director approval.')).toBeVisible();

    // 3. Open Approvals & Audit, approve the newly submitted PO, and verify SHA-256 chain
    await page.getByRole('button', { name: /Approvals & Audit/ }).click();
    await expect(
      page.getByRole('heading', {
        name: 'Human-in-the-Loop Approvals & Immutable Audit Ledger',
      })
    ).toBeVisible();
    await expect(
      page.getByText('PO Approval: PO-2026-1099 (Obsidian Cloud Infrastructure)')
    ).toBeVisible();

    await page.getByRole('button', { name: 'Approve', exact: true }).first().click();
    await expect(page.getByText(/Recorded HITL approved decision/i)).toBeVisible();

    await page.getByRole('button', { name: 'Verify Hash Chain Integrity' }).click();
    await expect(page.getByText(/SHA-256 Hash Chain Verified/i)).toBeVisible();
  });
});
