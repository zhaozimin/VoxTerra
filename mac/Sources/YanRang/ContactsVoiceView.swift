import SwiftUI

/*
 * [INPUT]: 依赖 WorkshopEngine(@EnvironmentObject)、Engine(@EnvironmentObject)、card()/clickable()、Color 令牌
 * [OUTPUT]: 对外提供 ContactsVoiceView（声纹名录：机主「我」麦克风朗读 20 秒一录双通 + 熟人声纹现场录制与管理）
 * [POS]: mac/YanRang 的本地声纹名录页面，展示与维护 voiceprints.sqlite 中长期沉淀的声纹资产
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */

struct ContactsVoiceView: View {
    @EnvironmentObject var engine: Engine
    @EnvironmentObject var workshop: WorkshopEngine
    @State private var editingID: String? = nil
    @State private var editingName = ""
    @State private var newFriendName = ""
    @State private var needNameHint = false
    @FocusState private var friendNameFocused: Bool

    private var selfRecord: EnrolledSpeaker? {
        workshop.contacts.first(where: { $0.role == "self" })
    }
    private var friendRecords: [EnrolledSpeaker] {
        workshop.contacts.filter { $0.role != "self" }
    }

    var body: some View {
        ScrollView {
            VStack(spacing: 14) {
                // 机主声纹卡：首选直接麦克风朗读 20 秒（同时同步实时 ECAPA + 离线 CAM++），无需上传音频文件
                VStack(alignment: .leading, spacing: 12) {
                    HStack(spacing: 16) {
                        Image(systemName: "person.wave.2.fill")
                            .font(.system(size: 30))
                            .foregroundStyle(Color.brand)
                            .frame(width: 50, height: 50)
                            .background(RoundedRectangle(cornerRadius: 12).fill(Color.brandSubtle))
                        VStack(alignment: .leading, spacing: 5) {
                            HStack(spacing: 8) {
                                Text("我的声纹（白天实时 + 夜间离线通用）")
                                    .font(.system(size: 18, weight: .bold))
                                if let me = selfRecord, me.sample_count > 0 {
                                    Text("CAM++ 已就绪 · \(me.sample_count) 条样本")
                                        .font(.system(size: 12.5, weight: .semibold))
                                        .padding(.horizontal, 9).padding(.vertical, 3)
                                        .background(Capsule().fill(Color.ok.opacity(0.14)))
                                        .foregroundStyle(Color.ok)
                                } else {
                                    Text("待升级离线 CAM++ 声纹")
                                        .font(.system(size: 12.5, weight: .semibold))
                                        .padding(.horizontal, 9).padding(.vertical, 3)
                                        .background(Capsule().fill(Color.warn.opacity(0.15)))
                                        .foregroundStyle(Color.warn)
                                }
                            }
                            if selfRecord == nil && engine.enrolled {
                                Text("你在「设置」里已有旧版实时声纹（ECAPA，192维），离线多人分离升级为精度更高的达摩院 CAM++（512维），两者无法换算。点右侧麦克风朗读 20 秒，即可一次同步实时与离线两套声纹，无需上传文件。")
                                    .font(.system(size: 14))
                                    .foregroundStyle(Color.textSecondary)
                                    .fixedSize(horizontal: false, vertical: true)
                            } else {
                                Text("直接用本机麦克风朗读 20 秒即可同时更新白天实时麦与夜间离线 MP3 的「我」声纹；也可在离线工坊里点「这是我」一键补录。")
                                    .font(.system(size: 14))
                                    .foregroundStyle(Color.textSecondary)
                                    .fixedSize(horizontal: false, vertical: true)
                            }
                        }
                        Spacer(minLength: 10)
                        VStack(alignment: .trailing, spacing: 7) {
                            Button { workshop.startMicEnroll(name: "我", seconds: 20) } label: {
                                Label(selfRecord == nil ? "麦克风朗读 20 秒注册" : "重新麦克风录制 20 秒", systemImage: "mic.fill")
                                    .font(.system(size: 14, weight: .medium))
                                    .frame(minWidth: 180)
                            }
                            .controlSize(.large)
                            .buttonStyle(.borderedProminent)
                            .tint(Color.brand)
                            .disabled(workshop.micEnrolling)
                            .clickable()

                            Button("或者从已有音频文件导入…") { workshop.enrollSelfFromAudioPicker() }
                                .buttonStyle(.plain)
                                .font(.system(size: 13))
                                .foregroundStyle(Color.textSecondary)
                                .disabled(workshop.micEnrolling)
                                .clickable()
                        }
                    }

                    if !workshop.noticeBanner.isEmpty || !workshop.lastError.isEmpty {
                        Divider()
                        if !workshop.lastError.isEmpty {
                            HStack(spacing: 6) {
                                Image(systemName: "exclamationmark.triangle.fill").foregroundStyle(Color.danger)
                                Text(workshop.lastError).font(.system(size: 13.5)).foregroundStyle(Color.danger)
                                Spacer()
                                if workshop.micPermissionDenied {
                                    Button("打开系统麦克风权限") { workshop.openMicPrivacySettings() }
                                        .controlSize(.regular).buttonStyle(.borderedProminent).tint(Color.brand).clickable()
                                }
                                Button("关闭") { workshop.lastError = ""; workshop.micPermissionDenied = false }
                                    .buttonStyle(.plain).font(.system(size: 13))
                            }
                        }
                        if !workshop.noticeBanner.isEmpty {
                            HStack(spacing: 6) {
                                Image(systemName: "checkmark.circle.fill").foregroundStyle(Color.ok)
                                Text(workshop.noticeBanner).font(.system(size: 13.5)).foregroundStyle(Color.appFg)
                                Spacer()
                                Button("关闭") { workshop.noticeBanner = "" }.buttonStyle(.plain).font(.system(size: 13))
                            }
                        }
                    }
                }
                .padding(18)
                .card()

                // 熟人声纹列表 + 现场录制新增熟人
                VStack(alignment: .leading, spacing: 12) {
                    HStack(spacing: 8) {
                        Text("常交流联系人声纹库")
                            .font(.system(size: 17, weight: .semibold))
                        Text("\(friendRecords.count) 人")
                            .font(.system(size: 13.5))
                            .foregroundStyle(Color.textSecondary)
                            .padding(.horizontal, 9).padding(.vertical, 3)
                            .background(Capsule().fill(Color.sunken))
                        Spacer()
                        TextField("新联系人姓名，如：老王", text: $newFriendName)
                            .textFieldStyle(.roundedBorder)
                            .font(.system(size: 14))
                            .focused($friendNameFocused)
                            .frame(width: 190)
                            .onChange(of: newFriendName) { _, v in
                                if !v.trimmingCharacters(in: .whitespaces).isEmpty { needNameHint = false }
                            }
                        Button {
                            let n = newFriendName.trimmingCharacters(in: .whitespacesAndNewlines)
                            guard !n.isEmpty else {
                                needNameHint = true
                                friendNameFocused = true
                                return
                            }
                            needNameHint = false
                            newFriendName = ""
                            workshop.startMicEnroll(name: n, seconds: 15)
                        } label: {
                            Label("麦克风录 15 秒", systemImage: "mic.badge.plus")
                        }
                        .controlSize(.regular)
                        .disabled(workshop.micEnrolling)
                        .clickable()

                        Button { workshop.refreshContacts() } label: {
                            Image(systemName: "arrow.clockwise")
                        }
                        .controlSize(.regular)
                        .clickable()
                    }
                    if needNameHint {
                        Text("请先在右上角输入框填写熟人姓名（如：老王），再点击「麦克风录 15 秒」。")
                            .font(.system(size: 13.5))
                            .foregroundStyle(Color.warn)
                    }
                    Divider()

                    if friendRecords.isEmpty {
                        VStack(spacing: 10) {
                            Text("还没有已备注的熟人声纹")
                                .font(.system(size: 16, weight: .medium))
                            Text("两种方式建档：① 在「离线工坊」听 3 秒片段把「说话人 A」备注为真实姓名后自动沉淀到这里；② 或在右上角直接输入姓名用麦克风现场录 15 秒。")
                                .font(.system(size: 14))
                                .foregroundStyle(Color.textTertiary)
                                .multilineTextAlignment(.center)
                                .frame(maxWidth: 620)
                        }
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 34)
                    } else {
                        ForEach(friendRecords) { sp in
                            HStack(spacing: 12) {
                                Circle().fill(Color.info).frame(width: 9, height: 9)
                                if editingID == sp.id {
                                    TextField("联系人姓名", text: $editingName)
                                        .textFieldStyle(.roundedBorder)
                                        .font(.system(size: 14))
                                        .frame(width: 170)
                                        .onSubmit {
                                            workshop.renameContact(id: sp.id, to: editingName)
                                            editingID = nil
                                        }
                                    Button("保存") {
                                        workshop.renameContact(id: sp.id, to: editingName)
                                        editingID = nil
                                    }
                                    .controlSize(.regular).buttonStyle(.borderedProminent).tint(Color.brand).clickable()
                                    Button("取消") { editingID = nil }.controlSize(.regular).clickable()
                                } else {
                                    Text(sp.name).font(.system(size: 16, weight: .semibold))
                                    Text("\(sp.sample_count) 条声纹样本")
                                        .font(.system(size: 13))
                                        .foregroundStyle(Color.textSecondary)
                                        .padding(.horizontal, 9).padding(.vertical, 3)
                                        .background(Capsule().fill(Color.sunken))
                                }
                                Spacer()
                                if editingID != sp.id {
                                    Button("改名") {
                                        editingID = sp.id
                                        editingName = sp.name
                                    }
                                    .controlSize(.regular).clickable()
                                    Button("删除") {
                                        workshop.deleteContact(id: sp.id)
                                    }
                                    .controlSize(.regular).foregroundStyle(Color.danger).clickable()
                                }
                            }
                            .padding(.horizontal, 14).padding(.vertical, 10)
                            .background(RoundedRectangle(cornerRadius: 8).fill(Color.appBg))
                        }
                    }
                }
                .padding(18)
                .card()
            }
            .padding(.horizontal, 20).padding(.bottom, 20).padding(.top, 4)
        }
        .background(Color.appBg)
        .onAppear { workshop.refreshContacts() }
    }
}
