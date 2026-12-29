/** 전체 페이지 이동(서버 경로, Duo 화면). 시험에서 교체할 수 있도록 객체 메서드로 제공한다. */
export const hardNav = {
  go(url: string) { window.location.href = url },
}
