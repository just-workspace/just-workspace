const { Fragment: e, computed: t, createCommentVNode: n, createElementBlock: r, createElementVNode: i, createTextVNode: a, defineComponent: o, inject: s, normalizeClass: c, onBeforeUnmount: l, onMounted: u, openBlock: d, ref: f, renderList: p, toDisplayString: m, unref: ee, vModelText: h, watch: g, withDirectives: _ } = window.__VUE__;
//#region sample-notes/frontend/page.vue?vue&type=script&setup=true&lang.ts
var v = {
	key: 0,
	class: "h-full flex"
}, te = {
	class: "w-64 shrink-0 border-r flex flex-col bg-card",
	style: { "max-width": "40vw" }
}, ne = { class: "p-3 border-b flex items-center justify-between" }, re = { class: "font-semibold text-sm" }, ie = [
	"disabled",
	"title",
	"aria-label"
], ae = { class: "flex-1 overflow-auto" }, oe = {
	key: 0,
	class: "p-4 text-center text-sm text-muted-foreground"
}, se = {
	key: 1,
	class: "p-4 text-center text-sm",
	role: "alert"
}, ce = { class: "text-destructive" }, le = {
	key: 2,
	class: "p-4 text-center text-sm text-muted-foreground"
}, ue = ["onClick"], de = { class: "font-medium truncate" }, fe = ["title"], pe = { class: "text-xs text-muted-foreground mt-0.5 truncate" }, me = { class: "flex-1 min-w-0 flex flex-col" }, he = ["role"], ge = { class: "flex-1" }, _e = {
	key: 1,
	class: "px-3 py-2 border-b text-sm flex flex-wrap items-center gap-2 bg-accent",
	role: "alert"
}, ve = { class: "flex-1" }, ye = ["disabled"], be = {
	key: 2,
	class: "flex-1 flex flex-col"
}, xe = { class: "p-3 border-b flex items-center gap-2" }, Se = ["placeholder"], Ce = ["disabled"], we = ["disabled"], Te = ["placeholder"], Ee = {
	key: 3,
	class: "flex-1 flex items-center justify-center text-muted-foreground"
}, y = { class: "text-center" }, b = { class: "text-sm" }, x = 255, S = 6048e5, C = /* @__PURE__ */ o({
	__name: "page",
	setup(o) {
		let C = s("pluginApi"), w = C.user, T = C.$fetch, E = f([]), D = f(!1), O = f(!1), k = f(""), A = f(!1), j = f(""), M = f(""), N = f(null), P = f(""), F = f(""), I = f(null), L = f(null), R = t(() => E.value.find((e) => e.id === N.value) || null), z = t(() => {
			let e = R.value;
			return e ? !e.updated_at || P.value !== e.title || F.value !== e.content : !1;
		}), De = {
			title: "메모",
			new: "새 메모",
			loading: "로딩 중...",
			retry: "다시 시도",
			empty: "메모가 없습니다",
			unsaved: "저장하지 않음",
			noTitle: "(제목 없음)",
			noContent: "(내용 없음)",
			close: "닫기",
			conflict: "다른 곳에서 먼저 수정된 메모입니다. 최신본을 불러오거나 내 편집으로 덮어쓰십시오.",
			takeServer: "최신본 불러오기",
			overwrite: "내 편집으로 덮어쓰기",
			titlePh: "제목",
			saveAsNew: "새 메모로 저장",
			saving: "저장 중...",
			save: "저장",
			saved: "저장됨",
			remove: "삭제",
			contentPh: "내용을 입력하십시오...",
			pick: "메모를 선택하거나 새로 만드십시오",
			done: "저장했습니다.",
			doneNew: "새 메모로 저장했습니다.",
			restored: "저장하지 않은 편집 내용을 복원했습니다. 확인 후 저장하십시오.",
			restoredDeleted: "서버에서 삭제된 메모의 편집 내용을 복원했습니다. 유지하려면 새 메모로 저장하십시오.",
			askDiscard: "저장하지 않은 편집 내용이 있습니다. 버리고 계속하시겠습니까?",
			askTake: "내 편집 내용을 버리고 최신본을 불러오시겠습니까?",
			askDelete: "이 메모를 삭제하시겠습니까?",
			"act.list": "메모 목록을 조회",
			"act.create": "메모를 생성",
			"act.save": "저장",
			"act.delete": "삭제",
			"e.401": "로그인이 만료되어 {a}하지 못했습니다. 편집 내용은 이 브라우저에 임시 보관되며 다시 로그인하면 복원됩니다.",
			"e.403": "권한이 없어 {a}하지 못했습니다.",
			"e.404": "메모가 이미 삭제되어 {a}하지 못했습니다.",
			"e.409": "다른 곳에서 먼저 수정되어 {a}하지 못했습니다.",
			"e.422": "입력 내용이 너무 길거나 올바르지 않은 문자가 있어 {a}하지 못했습니다.",
			"e.429": "요청이 너무 많아 {a}하지 못했습니다. 잠시 후 다시 시도하십시오.",
			"e.5xx": "서버 오류로 {a}하지 못했습니다. 잠시 후 다시 시도하십시오.",
			"e.net": "네트워크 오류로 {a}하지 못했습니다. 연결을 확인한 후 다시 시도하십시오."
		}, Oe = {
			title: "Notes",
			new: "New note",
			loading: "Loading...",
			retry: "Try again",
			empty: "No notes",
			unsaved: "Not saved",
			noTitle: "(Untitled)",
			noContent: "(Empty)",
			close: "Close",
			conflict: "This note was changed elsewhere. Load the latest version or overwrite it with your edits.",
			takeServer: "Load latest",
			overwrite: "Overwrite with my edits",
			titlePh: "Title",
			saveAsNew: "Save as new note",
			saving: "Saving...",
			save: "Save",
			saved: "Saved",
			remove: "Delete",
			contentPh: "Enter text...",
			pick: "Select a note or create a new one",
			done: "Saved.",
			doneNew: "Saved as a new note.",
			restored: "Unsaved edits were restored. Review and save them.",
			restoredDeleted: "Edits of a note deleted on the server were restored. Save it as a new note to keep it.",
			askDiscard: "You have unsaved edits. Discard them and continue?",
			askTake: "Discard your edits and load the latest version?",
			askDelete: "Delete this note?",
			"act.list": "load notes",
			"act.create": "create the note",
			"act.save": "save",
			"act.delete": "delete the note",
			"e.401": "Could not {a}: your sign-in has expired. Your edits are kept in this browser and restored after you sign in again.",
			"e.403": "Could not {a}: you do not have permission.",
			"e.404": "Could not {a}: the note was already deleted.",
			"e.409": "Could not {a}: the note was changed elsewhere first.",
			"e.422": "Could not {a}: the text is too long or contains invalid characters.",
			"e.429": "Could not {a}: too many requests. Try again later.",
			"e.5xx": "Could not {a} because of a server error. Try again later.",
			"e.net": "Could not {a} because of a network error. Check your connection and try again."
		}, B = (e, t = "") => (((document.documentElement.lang || "ko").toLowerCase().startsWith("en") ? Oe : De)[e] ?? e).replace("{a}", t);
		function V(e) {
			return e?.statusCode ?? e?.status ?? e?.response?.status;
		}
		function H(e) {
			let t = e?.data?.detail;
			return typeof t == "string" ? t : t && typeof t.message == "string" ? t.message : "";
		}
		function U(e, t) {
			let n = V(e), r = B(`act.${t}`);
			return n === 401 ? B("e.401", r) : n === 403 ? H(e) || B("e.403", r) : n === 404 ? B("e.404", r) : n === 409 ? H(e) || B("e.409", r) : B(n === 413 || n === 422 ? "e.422" : n === 429 ? "e.429" : n && n >= 500 ? "e.5xx" : "e.net", r);
		}
		function W() {
			let e = w.value?.id;
			return e ? `sample-notes:draft:${e}` : null;
		}
		function G() {
			let e = W();
			if (e) try {
				z.value && N.value ? localStorage.setItem(e, JSON.stringify({
					id: N.value,
					title: P.value,
					content: F.value,
					base: I.value,
					saved_at: Date.now()
				})) : localStorage.removeItem(e);
			} catch {}
		}
		function ke() {
			let e = W();
			if (!e) return null;
			try {
				let t = localStorage.getItem(e);
				if (!t) return null;
				let n = JSON.parse(t);
				return !n || typeof n.id != "string" || !n.saved_at || Date.now() - n.saved_at > S ? (localStorage.removeItem(e), null) : n;
			} catch {
				return null;
			}
		}
		let K = null;
		g([P, F], () => {
			K && clearTimeout(K), K = setTimeout(G, 400);
		});
		async function q() {
			D.value = !0, k.value = "";
			try {
				let e = await T("/api/plugins/notes");
				E.value = e.notes, O.value = !0, Ae();
			} catch (e) {
				k.value = U(e, "list");
			} finally {
				D.value = !1;
			}
		}
		function Ae() {
			if (N.value) return;
			let e = ke();
			if (!e) return;
			let t = E.value.find((t) => t.id === e.id);
			t ? t.title === e.title && t.content === e.content ? G() : (N.value = t.id, P.value = e.title, F.value = e.content, I.value = e.base ?? t.updated_at, M.value = B("restored")) : (E.value.unshift({
				id: e.id,
				title: e.title,
				content: e.content,
				created_at: "",
				updated_at: ""
			}), N.value = e.id, P.value = e.title, F.value = e.content, I.value = null, M.value = B("restoredDeleted"));
		}
		function J() {
			return !z.value || confirm(B("askDiscard"));
		}
		function Y(e) {
			N.value = e.id, P.value = e.title, F.value = e.content, I.value = e.updated_at, L.value = null, j.value = "", M.value = "";
		}
		function je(e) {
			e.id !== N.value && J() && Y(e);
		}
		async function Me() {
			if (J()) {
				A.value = !0, j.value = "";
				try {
					let e = await T("/api/plugins/notes", {
						method: "POST",
						body: {
							title: B("new"),
							content: ""
						}
					});
					E.value.unshift(e), Y(e);
				} catch (e) {
					j.value = U(e, "create");
				} finally {
					A.value = !1;
				}
			}
		}
		function X(e) {
			let t = E.value.findIndex((t) => t.id === e.id);
			t >= 0 ? E.value[t] = e : E.value.unshift(e);
		}
		function Z(e) {
			E.value = E.value.filter((t) => t.id !== e);
		}
		async function Q(e = !1) {
			if (!N.value) return;
			let t = N.value;
			A.value = !0, j.value = "", M.value = "";
			try {
				let n = {
					title: P.value,
					content: F.value
				}, r = e && L.value ? L.value.updated_at : I.value;
				r && (n.base_updated_at = r);
				let i = await T(`/api/plugins/notes/${t}`, {
					method: "PATCH",
					body: n
				});
				X(i), N.value === t && (I.value = i.updated_at), L.value = null, M.value = B("done"), G();
			} catch (e) {
				let n = V(e);
				n === 409 && e?.data?.detail?.current ? L.value = e.data.detail.current : n === 404 && (Z(t), E.value.unshift({
					id: t,
					title: P.value,
					content: F.value,
					created_at: "",
					updated_at: ""
				}), I.value = null), j.value = U(e, "save"), G();
			} finally {
				A.value = !1;
			}
		}
		async function Ne() {
			let e = N.value;
			A.value = !0, j.value = "";
			try {
				let t = await T("/api/plugins/notes", {
					method: "POST",
					body: {
						title: P.value,
						content: F.value
					}
				});
				e && Z(e), E.value.unshift(t), Y(t), M.value = B("doneNew"), G();
			} catch (e) {
				j.value = U(e, "save");
			} finally {
				A.value = !1;
			}
		}
		function Pe() {
			L.value && confirm(B("askTake")) && (X(L.value), Y(L.value), G());
		}
		async function Fe(e) {
			if (confirm(B("askDelete"))) {
				j.value = "";
				try {
					await T(`/api/plugins/notes/${e}`, { method: "DELETE" });
				} catch (e) {
					if (V(e) !== 404) {
						j.value = U(e, "delete");
						return;
					}
				}
				Z(e), N.value === e && (N.value = null, P.value = "", F.value = "", I.value = null, L.value = null, G());
			}
		}
		function $(e) {
			z.value && (G(), e.preventDefault(), e.returnValue = "");
		}
		return u(() => {
			window.addEventListener("beforeunload", $);
		}), l(() => {
			window.removeEventListener("beforeunload", $), K && clearTimeout(K), G();
		}), g(w, (e) => {
			e && !O.value && !D.value && q();
		}, { immediate: !0 }), (t, o) => ee(w) ? (d(), r("div", v, [
			n(" 사이드바: 메모 목록 "),
			i("div", te, [i("div", ne, [i("h2", re, m(B("title")), 1), i("button", {
				onClick: Me,
				disabled: A.value,
				title: B("new"),
				"aria-label": B("new"),
				class: "w-7 h-7 rounded-md flex items-center justify-center hover:bg-accent text-muted-foreground hover:text-foreground transition-colors"
			}, [...o[6] ||= [i("svg", {
				xmlns: "http://www.w3.org/2000/svg",
				viewBox: "0 0 24 24",
				fill: "none",
				stroke: "currentColor",
				"stroke-width": "2",
				"stroke-linecap": "round",
				"stroke-linejoin": "round",
				class: "h-4 w-4"
			}, [i("line", {
				x1: "12",
				y1: "5",
				x2: "12",
				y2: "19"
			}), i("line", {
				x1: "5",
				y1: "12",
				x2: "19",
				y2: "12"
			})], -1)]], 8, ie)]), i("div", ae, [D.value ? (d(), r("div", oe, m(B("loading")), 1)) : k.value ? (d(), r("div", se, [i("p", ce, m(k.value), 1), i("button", {
				onClick: q,
				class: "mt-2 px-3 py-1 text-xs font-medium rounded-md border hover:bg-accent transition-colors"
			}, m(B("retry")), 1)])) : E.value.length === 0 ? (d(), r("div", le, m(B("empty")), 1)) : (d(!0), r(e, { key: 3 }, p(E.value, (e) => (d(), r("button", {
				key: e.id,
				onClick: (t) => je(e),
				class: c(["w-full text-left px-3 py-2.5 border-b text-sm transition-colors", N.value === e.id ? "bg-accent" : "hover:bg-accent/50"])
			}, [i("div", de, [N.value === e.id && z.value ? (d(), r("span", {
				key: 0,
				class: "text-primary",
				title: B("unsaved")
			}, "● ", 8, fe)) : n("v-if", !0), a(m(e.title || B("noTitle")), 1)]), i("div", pe, m(e.content?.substring(0, 50) || B("noContent")), 1)], 10, ue))), 128))])]),
			n(" 편집기 "),
			i("div", me, [
				j.value || M.value ? (d(), r("div", {
					key: 0,
					class: c(["px-3 py-2 border-b text-sm flex items-center gap-2", j.value ? "text-destructive" : "text-muted-foreground"]),
					role: j.value ? "alert" : "status"
				}, [i("span", ge, m(j.value || M.value), 1), j.value ? (d(), r("button", {
					key: 0,
					onClick: o[0] ||= (e) => j.value = "",
					class: "text-xs underline"
				}, m(B("close")), 1)) : n("v-if", !0)], 10, he)) : n("v-if", !0),
				L.value ? (d(), r("div", _e, [
					i("span", ve, m(B("conflict")), 1),
					i("button", {
						onClick: Pe,
						class: "px-2 py-1 text-xs rounded-md border hover:bg-background"
					}, m(B("takeServer")), 1),
					i("button", {
						onClick: o[1] ||= (e) => Q(!0),
						disabled: A.value,
						class: "px-2 py-1 text-xs rounded-md border hover:bg-background"
					}, m(B("overwrite")), 9, ye)
				])) : n("v-if", !0),
				R.value ? (d(), r("div", be, [i("div", xe, [
					_(i("input", {
						autocomplete: "off",
						"onUpdate:modelValue": o[2] ||= (e) => P.value = e,
						maxlength: x,
						placeholder: B("titlePh"),
						class: "flex-1 min-w-0 bg-transparent border-none text-lg font-semibold focus:outline-none"
					}, null, 8, Se), [[h, P.value]]),
					R.value.updated_at ? (d(), r("button", {
						key: 1,
						onClick: o[3] ||= (e) => Q(),
						disabled: A.value,
						class: "shrink-0 whitespace-nowrap px-3 py-1.5 text-sm font-medium rounded-md bg-primary text-primary-foreground hover:bg-primary/90 transition-colors disabled:opacity-50"
					}, m(A.value ? B("saving") : z.value ? B("save") : B("saved")), 9, we)) : (d(), r("button", {
						key: 0,
						onClick: Ne,
						disabled: A.value,
						class: "shrink-0 whitespace-nowrap px-3 py-1.5 text-sm font-medium rounded-md bg-primary text-primary-foreground hover:bg-primary/90 transition-colors disabled:opacity-50"
					}, m(B("saveAsNew")), 9, Ce)),
					i("button", {
						onClick: o[4] ||= (e) => Fe(R.value.id),
						class: "shrink-0 whitespace-nowrap px-3 py-1.5 text-sm font-medium rounded-md border hover:bg-destructive hover:text-destructive-foreground transition-colors"
					}, m(B("remove")), 1)
				]), _(i("textarea", {
					autocomplete: "off",
					"onUpdate:modelValue": o[5] ||= (e) => F.value = e,
					placeholder: B("contentPh"),
					class: "flex-1 p-4 bg-transparent resize-none focus:outline-none text-sm leading-relaxed"
				}, null, 8, Te), [[h, F.value]])])) : (d(), r("div", Ee, [i("div", y, [o[7] ||= i("svg", {
					xmlns: "http://www.w3.org/2000/svg",
					viewBox: "0 0 24 24",
					fill: "none",
					stroke: "currentColor",
					"stroke-width": "1.5",
					"stroke-linecap": "round",
					"stroke-linejoin": "round",
					class: "h-12 w-12 mx-auto mb-3 opacity-40"
				}, [i("path", { d: "M12 20h9 M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z" })], -1), i("p", b, m(B("pick")), 1)])]))
			])
		])) : n("v-if", !0);
	}
});
//#endregion
export { C as default };
