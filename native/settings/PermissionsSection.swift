// «Разрешения»: every macOS permission with a live status and one button.
// Python decides everything (status, which button, which one is primary);
// a click sends `perm_request {id}` or `perm_restart`.

import SwiftUI

struct PermissionsSection: View {
    @EnvironmentObject private var store: Store

    var body: some View {
        if let p = store.snap?.data.permissions {
            SectionHeader(title: store.s("perm.title"), lede: store.s("perm.lede"))
                .padding(.bottom, 26)

            if p.restart {
                Box { RestartRow() }.padding(.bottom, 8)
            } else if p.ready {
                Box { ReadyRow() }.padding(.bottom, 8)
            }

            group("perm.group.required", p.rows.filter { $0.required })
            group("perm.group.optional", p.rows.filter { !$0.required })
        }
    }

    @ViewBuilder
    private func group(_ title: String, _ rows: [PermissionRow]) -> some View {
        GroupHeader(store.s(title))
        Box {
            ForEach(Array(rows.enumerated()), id: \.element.id) { i, row in
                if i > 0 { RowSep() }
                PermissionRowView(row: row)
            }
        }
    }
}

private struct PermissionRowView: View {
    @EnvironmentObject private var store: Store
    let row: PermissionRow

    var body: some View {
        let title = store.s("perm.\(row.id)")
        let caption = store.s("perm.\(row.id).hint")
        let status = store.s("perm.status.\(row.status)")
        HStack(alignment: .center, spacing: 20) {
            // Mark + title + caption read as one VoiceOver element.
            HStack(alignment: .center, spacing: 14) {
                mark
                    .font(.system(size: 12, weight: .semibold))
                    .frame(width: 16)
                    .accessibilityHidden(true)
                VStack(alignment: .leading, spacing: 0) {
                    Text(title).foregroundColor(T.ink).type(.ui, 13.5)
                        .fixedSize(horizontal: false, vertical: true)
                    CaptionText(text: caption).padding(.top, 2)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .accessibilityElement(children: .ignore)
            .accessibilityLabel("\(title), \(caption), \(status)")
            if let b = row.button {
                let btnTitle = store.s(b == "allow" ? "perm.allow" : "perm.open")
                ConsoleButton(title: btnTitle,
                              icon: b == "open" ? "arrow.up.right" : nil,
                              kind: row.primary ? .primary : .normal) {
                    store.action("perm_request", ["id": row.id])
                }
                .accessibilityLabel("\(btnTitle) — \(title)")
            }
        }
        .padding(.leading, 14)
        .padding(.trailing, 14)
        .padding(.vertical, 12)
    }

    @ViewBuilder private var mark: some View {
        switch row.status {
        case "granted": Image(systemName: "checkmark").foregroundColor(T.ok)
        case "missing": Image(systemName: "xmark").foregroundColor(T.danger)
        default: Image(systemName: "minus").foregroundColor(T.ink3)
        }
    }
}

private struct RestartRow: View {
    @EnvironmentObject private var store: Store

    var body: some View {
        HStack(alignment: .center, spacing: 20) {
            Text(store.s("perm.restart.text"))
                .foregroundColor(T.ink)
                .type(.ui, 13.5)
                .fixedSize(horizontal: false, vertical: true)
                .frame(maxWidth: .infinity, alignment: .leading)
            ConsoleButton(title: store.s("perm.restart"), icon: "arrow.clockwise", kind: .primary) {
                store.action("perm_restart")
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 12)
        .background(T.accentBg)
    }
}

private struct ReadyRow: View {
    @EnvironmentObject private var store: Store

    var body: some View {
        HStack(alignment: .center, spacing: 10) {
            Image(systemName: "checkmark.circle.fill").foregroundColor(T.ok)
            Text(store.s("perm.ready")).foregroundColor(T.ink).type(.ui, 13.5)
            Spacer(minLength: 0)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 12)
    }
}
