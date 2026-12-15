const stages = ['New', 'Confirmed', 'Fixing', 'Fixed'];

export function seedProjects() {
  return [
    {
      id: 'member-hub', name: 'Member Hub', subject: 'Membership website',
      website: 'https://members.example.com', color: 'mint', icon: 'layers', favorite: true,
      requests: [
        { id: 'QA-104', title: 'Membership renewal date is missing on mobile', status: 'New' },
        { id: 'QA-103', title: 'Profile photo disappears after saving', status: 'Confirmed' },
        { id: 'QA-102', title: 'Reset password email opens an expired link', status: 'Fixing' },
        { id: 'QA-101', title: 'Digital member card shows the previous tier', status: 'Fixed' },
      ],
      requirements: ['Show the current membership tier on the digital card.', 'Send a confirmation email after renewal.'],
    },
    {
      id: 'merchant-console', name: 'Merchant Console', subject: 'Merchant administration',
      website: 'https://merchants.example.com', color: 'peach', icon: 'storefront', favorite: true,
      requests: [
        { id: 'QA-203', title: 'Date filter resets after opening an order', status: 'New' },
        { id: 'QA-202', title: 'Export omits the last day of the selected range', status: 'Fixing' },
        { id: 'QA-201', title: 'Store manager can no longer edit opening hours', status: 'Confirmed' },
      ],
      requirements: ['Limit order exports to the selected store and date range.'],
    },
    {
      id: 'rewards-portal', name: 'Rewards Portal', subject: 'Loyalty and redemptions',
      website: 'https://rewards.example.com', color: 'lavender', icon: 'gift', favorite: false,
      requests: [
        { id: 'QA-302', title: 'Redeemed voucher still appears as available', status: 'New' },
        { id: 'QA-301', title: 'Points balance takes two refreshes to update', status: 'Fixed' },
      ],
      requirements: ['Show redeemed vouchers in the member’s redemption history.'],
    },
    {
      id: 'help-centre', name: 'Help Centre', subject: 'Customer support website',
      website: 'https://help.example.com', color: 'blue', icon: 'book', favorite: false,
      requests: [],
      requirements: [],
    },
  ];
}

function escapeText(value) {
  const entities = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
  return String(value ?? '').replace(/[&<>"']/g, character => entities[character]);
}

function record(request, showStatus) {
  const status = stages.includes(request.status) ? request.status.toLowerCase() : '';
  return `<li class="record">
    <div class="row-title"><span class="item-id">${escapeText(request.id)}</span>
    <span class="item-title">${escapeText(request.title)}</span></div>
    ${showStatus ? `<span class="pill ${status}">${escapeText(request.status)}</span>` : ''}
  </li>`;
}

export function workspaceView(project, tab) {
  if (tab === 'requirements') {
    if (!project.requirements.length) return '<div class="panel empty">No requirements yet.</div>';
    return `<ul class="panel" aria-label="Project requirements">${project.requirements.map(requirement =>
      `<li class="record"><span class="item-title">${escapeText(requirement)}</span></li>`
    ).join('')}</ul>`;
  }

  if (tab === 'board') {
    return `<div class="board">${stages.map(stage => {
      const items = project.requests.filter(request => request.status === stage);
      return `<section class="lane"><div class="lane-head"><h3>${stage}</h3><span>${items.length}</span></div>
        ${items.length
          ? `<ul aria-label="${stage} tickets">${items.map(item => record(item, false)).join('')}</ul>`
          : '<p class="empty">No tickets</p>'}
      </section>`;
    }).join('')}</div>`;
  }

  if (!project.requests.length) return '<div class="panel empty">No feedback yet.</div>';
  return `<ul class="panel" aria-label="Project feedback">${project.requests.map(item => record(item, true)).join('')}</ul>`;
}
