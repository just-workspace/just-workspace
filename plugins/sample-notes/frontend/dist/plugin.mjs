const { Fragment: e, computed: t, createCommentVNode: n, createElementBlock: r, createElementVNode: i, createTextVNode: ee, defineComponent: a, inject: o, normalizeClass: s, onBeforeUnmount: c, onMounted: l, openBlock: u, ref: d, renderList: f, toDisplayString: p, unref: m, vModelText: h, watch: g, withDirectives: _ } = window.__VUE__;
//#region sample-notes/frontend/page.vue?vue&type=script&setup=true&lang.ts
var te = {
	key: 0,
	class: "h-full flex"
}, ne = { class: "w-64 border-r flex flex-col bg-card" }, re = { class: "p-3 border-b flex items-center justify-between" }, ie = { class: "font-semibold text-sm" }, ae = [
	"disabled",
	"title",
	"aria-label"
], oe = { class: "flex-1 overflow-auto" }, se = {
	key: 0,
	class: "p-4 text-center text-sm text-muted-foreground"
}, ce = {
	key: 1,
	class: "p-4 text-center text-sm",
	role: "alert"
}, le = { class: "text-destructive" }, ue = {
	key: 2,
	class: "p-4 text-center text-sm text-muted-foreground"
}, de = ["onClick"], fe = { class: "font-medium truncate" }, pe = ["title"], me = { class: "text-xs text-muted-foreground mt-0.5 truncate" }, he = { class: "flex-1 flex flex-col" }, ge = ["role"], _e = { class: "flex-1" }, ve = {
	key: 1,
	class: "px-3 py-2 border-b text-sm flex flex-wrap items-center gap-2 bg-accent",
	role: "alert"
}, ye = { class: "flex-1" }, be = ["disabled"], xe = {
	key: 2,
	class: "flex-1 flex flex-col"
}, Se = { class: "p-3 border-b flex items-center gap-2" }, Ce = ["placeholder"], we = ["disabled"], Te = ["disabled"], Ee = ["placeholder"], De = {
	key: 3,
	class: "flex-1 flex items-center justify-center text-muted-foreground"
}, v = { class: "text-center" }, y = { class: "text-sm" }, b = 255, x = 6048e5, S = /* @__PURE__ */ a({
	__name: "page",
	setup(a) {
		let S = o("pluginApi"), C = S.user, w = S.$fetch, T = d([]), E = d(!1), D = d(!1), O = d(""), k = d(!1), A = d(""), j = d(""), M = d(null), N = d(""), P = d(""), F = d(null), I = d(null), L = t(() => T.value.find((e) => e.id === M.value) || null), R = t(() => {
			let e = L.value;
			return e ? !e.updated_at || N.value !== e.title || P.value !== e.content : !1;
		}), Oe = (document.documentElement.lang || "ko").toLowerCase().startsWith("en") ? {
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
		} : {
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
		}, z = (e, t = "") => (Oe[e] ?? e).replace("{a}", t);
		function B(e) {
			return e?.statusCode ?? e?.status ?? e?.response?.status;
		}
		function V(e) {
			let t = e?.data?.detail;
			return typeof t == "string" ? t : t && typeof t.message == "string" ? t.message : "";
		}
		function H(e, t) {
			let n = B(e), r = z(`act.${t}`);
			return n === 401 ? z("e.401", r) : n === 403 ? V(e) || z("e.403", r) : n === 404 ? z("e.404", r) : n === 409 ? V(e) || z("e.409", r) : z(n === 413 || n === 422 ? "e.422" : n === 429 ? "e.429" : n && n >= 500 ? "e.5xx" : "e.net", r);
		}
		function U() {
			let e = C.value?.id;
			return e ? `sample-notes:draft:${e}` : null;
		}
		function W() {
			let e = U();
			if (e) try {
				R.value && M.value ? localStorage.setItem(e, JSON.stringify({
					id: M.value,
					title: N.value,
					content: P.value,
					base: F.value,
					saved_at: Date.now()
				})) : localStorage.removeItem(e);
			} catch {}
		}
		function ke() {
			let e = U();
			if (!e) return null;
			try {
				let t = localStorage.getItem(e);
				if (!t) return null;
				let n = JSON.parse(t);
				return !n || typeof n.id != "string" || !n.saved_at || Date.now() - n.saved_at > x ? (localStorage.removeItem(e), null) : n;
			} catch {
				return null;
			}
		}
		let G = null;
		g([N, P], () => {
			G && clearTimeout(G), G = setTimeout(W, 400);
		});
		async function K() {
			E.value = !0, O.value = "";
			try {
				let e = await w("/api/plugins/notes");
				T.value = e.notes, D.value = !0, Ae();
			} catch (e) {
				O.value = H(e, "list");
			} finally {
				E.value = !1;
			}
		}
		function Ae() {
			if (M.value) return;
			let e = ke();
			if (!e) return;
			let t = T.value.find((t) => t.id === e.id);
			t ? t.title === e.title && t.content === e.content ? W() : (M.value = t.id, N.value = e.title, P.value = e.content, F.value = e.base ?? t.updated_at, j.value = z("restored")) : (T.value.unshift({
				id: e.id,
				title: e.title,
				content: e.content,
				created_at: "",
				updated_at: ""
			}), M.value = e.id, N.value = e.title, P.value = e.content, F.value = null, j.value = z("restoredDeleted"));
		}
		function q() {
			return !R.value || confirm(z("askDiscard"));
		}
		function J(e) {
			M.value = e.id, N.value = e.title, P.value = e.content, F.value = e.updated_at, I.value = null, A.value = "", j.value = "";
		}
		function je(e) {
			e.id !== M.value && q() && J(e);
		}
		async function Y() {
			if (q()) {
				k.value = !0, A.value = "";
				try {
					let e = await w("/api/plugins/notes", {
						method: "POST",
						body: {
							title: z("new"),
							content: ""
						}
					});
					T.value.unshift(e), J(e);
				} catch (e) {
					A.value = H(e, "create");
				} finally {
					k.value = !1;
				}
			}
		}
		function X(e) {
			let t = T.value.findIndex((t) => t.id === e.id);
			t >= 0 ? T.value[t] = e : T.value.unshift(e);
		}
		function Z(e) {
			T.value = T.value.filter((t) => t.id !== e);
		}
		async function Q(e = !1) {
			if (!M.value) return;
			let t = M.value;
			k.value = !0, A.value = "", j.value = "";
			try {
				let n = {
					title: N.value,
					content: P.value
				}, r = e && I.value ? I.value.updated_at : F.value;
				r && (n.base_updated_at = r);
				let i = await w(`/api/plugins/notes/${t}`, {
					method: "PATCH",
					body: n
				});
				X(i), M.value === t && (F.value = i.updated_at), I.value = null, j.value = z("done"), W();
			} catch (e) {
				let n = B(e);
				n === 409 && e?.data?.detail?.current ? I.value = e.data.detail.current : n === 404 && (Z(t), T.value.unshift({
					id: t,
					title: N.value,
					content: P.value,
					created_at: "",
					updated_at: ""
				}), F.value = null), A.value = H(e, "save"), W();
			} finally {
				k.value = !1;
			}
		}
		async function Me() {
			let e = M.value;
			k.value = !0, A.value = "";
			try {
				let t = await w("/api/plugins/notes", {
					method: "POST",
					body: {
						title: N.value,
						content: P.value
					}
				});
				e && Z(e), T.value.unshift(t), J(t), j.value = z("doneNew"), W();
			} catch (e) {
				A.value = H(e, "save");
			} finally {
				k.value = !1;
			}
		}
		function Ne() {
			I.value && confirm(z("askTake")) && (X(I.value), J(I.value), W());
		}
		async function Pe(e) {
			if (confirm(z("askDelete"))) {
				A.value = "";
				try {
					await w(`/api/plugins/notes/${e}`, { method: "DELETE" });
				} catch (e) {
					if (B(e) !== 404) {
						A.value = H(e, "delete");
						return;
					}
				}
				Z(e), M.value === e && (M.value = null, N.value = "", P.value = "", F.value = null, I.value = null, W());
			}
		}
		function $(e) {
			R.value && (W(), e.preventDefault(), e.returnValue = "");
		}
		return l(() => {
			window.addEventListener("beforeunload", $);
		}), c(() => {
			window.removeEventListener("beforeunload", $), G && clearTimeout(G), W();
		}), g(C, (e) => {
			e && !D.value && !E.value && K();
		}, { immediate: !0 }), (t, a) => m(C) ? (u(), r("div", te, [
			n(" 사이드바: 메모 목록 "),
			i("div", ne, [i("div", re, [i("h2", ie, p(z("title")), 1), i("button", {
				onClick: Y,
				disabled: k.value,
				title: z("new"),
				"aria-label": z("new"),
				class: "w-7 h-7 rounded-md flex items-center justify-center hover:bg-accent text-muted-foreground hover:text-foreground transition-colors"
			}, [...a[6] ||= [i("svg", {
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
			})], -1)]], 8, ae)]), i("div", oe, [E.value ? (u(), r("div", se, p(z("loading")), 1)) : O.value ? (u(), r("div", ce, [i("p", le, p(O.value), 1), i("button", {
				onClick: K,
				class: "mt-2 px-3 py-1 text-xs font-medium rounded-md border hover:bg-accent transition-colors"
			}, p(z("retry")), 1)])) : T.value.length === 0 ? (u(), r("div", ue, p(z("empty")), 1)) : (u(!0), r(e, { key: 3 }, f(T.value, (e) => (u(), r("button", {
				key: e.id,
				onClick: (t) => je(e),
				class: s(["w-full text-left px-3 py-2.5 border-b text-sm transition-colors", M.value === e.id ? "bg-accent" : "hover:bg-accent/50"])
			}, [i("div", fe, [M.value === e.id && R.value ? (u(), r("span", {
				key: 0,
				class: "text-primary",
				title: z("unsaved")
			}, "● ", 8, pe)) : n("v-if", !0), ee(p(e.title || z("noTitle")), 1)]), i("div", me, p(e.content?.substring(0, 50) || z("noContent")), 1)], 10, de))), 128))])]),
			n(" 편집기 "),
			i("div", he, [
				A.value || j.value ? (u(), r("div", {
					key: 0,
					class: s(["px-3 py-2 border-b text-sm flex items-center gap-2", A.value ? "text-destructive" : "text-muted-foreground"]),
					role: A.value ? "alert" : "status"
				}, [i("span", _e, p(A.value || j.value), 1), A.value ? (u(), r("button", {
					key: 0,
					onClick: a[0] ||= (e) => A.value = "",
					class: "text-xs underline"
				}, p(z("close")), 1)) : n("v-if", !0)], 10, ge)) : n("v-if", !0),
				I.value ? (u(), r("div", ve, [
					i("span", ye, p(z("conflict")), 1),
					i("button", {
						onClick: Ne,
						class: "px-2 py-1 text-xs rounded-md border hover:bg-background"
					}, p(z("takeServer")), 1),
					i("button", {
						onClick: a[1] ||= (e) => Q(!0),
						disabled: k.value,
						class: "px-2 py-1 text-xs rounded-md border hover:bg-background"
					}, p(z("overwrite")), 9, be)
				])) : n("v-if", !0),
				L.value ? (u(), r("div", xe, [i("div", Se, [
					_(i("input", {
						autocomplete: "off",
						"onUpdate:modelValue": a[2] ||= (e) => N.value = e,
						maxlength: b,
						placeholder: z("titlePh"),
						class: "flex-1 bg-transparent border-none text-lg font-semibold focus:outline-none"
					}, null, 8, Ce), [[h, N.value]]),
					L.value.updated_at ? (u(), r("button", {
						key: 1,
						onClick: a[3] ||= (e) => Q(),
						disabled: k.value,
						class: "px-3 py-1.5 text-sm font-medium rounded-md bg-primary text-primary-foreground hover:bg-primary/90 transition-colors disabled:opacity-50"
					}, p(k.value ? z("saving") : R.value ? z("save") : z("saved")), 9, Te)) : (u(), r("button", {
						key: 0,
						onClick: Me,
						disabled: k.value,
						class: "px-3 py-1.5 text-sm font-medium rounded-md bg-primary text-primary-foreground hover:bg-primary/90 transition-colors disabled:opacity-50"
					}, p(z("saveAsNew")), 9, we)),
					i("button", {
						onClick: a[4] ||= (e) => Pe(L.value.id),
						class: "px-3 py-1.5 text-sm font-medium rounded-md border hover:bg-destructive hover:text-destructive-foreground transition-colors"
					}, p(z("remove")), 1)
				]), _(i("textarea", {
					autocomplete: "off",
					"onUpdate:modelValue": a[5] ||= (e) => P.value = e,
					placeholder: z("contentPh"),
					class: "flex-1 p-4 bg-transparent resize-none focus:outline-none text-sm leading-relaxed"
				}, null, 8, Ee), [[h, P.value]])])) : (u(), r("div", De, [i("div", v, [a[7] ||= i("svg", {
					xmlns: "http://www.w3.org/2000/svg",
					viewBox: "0 0 24 24",
					fill: "none",
					stroke: "currentColor",
					"stroke-width": "1.5",
					"stroke-linecap": "round",
					"stroke-linejoin": "round",
					class: "h-12 w-12 mx-auto mb-3 opacity-40"
				}, [i("path", { d: "M12 20h9 M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z" })], -1), i("p", y, p(z("pick")), 1)])]))
			])
		])) : n("v-if", !0);
	}
});
//#endregion
export { S as default };
