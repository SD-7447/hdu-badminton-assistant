{
  const dialog = document.getElementById('booking-history')
  const list = document.getElementById('history-runs')
  const status = document.getElementById('history-status')
  const more = document.getElementById('history-more')
  const titles = {
    RUNNING: '进行中', SUCCESS: '成功', ERROR: '失败', NO_AVAILABILITY: '未抢到',
    STOPPED: '已停止', INTERRUPTED: '异常中断', UNKNOWN: '待核对', EXPIRED: '窗口已结束',
  }
  let generation = 0
  let offset = 0

  function element(tag, text) {
    const node = document.createElement(tag)
    if (text) node.textContent = text
    return node
  }

  function formatTime(value) {
    return value ? value.slice(0, 23).replace('T', ' ').split('+')[0] : ''
  }

  function renderRun(run) {
    const row = element('details')
    row.className = 'history-run'
    const summary = element('summary')
    summary.append(element('span', run.target_date + ' · ' + (titles[run.state] || run.state)))
    if (run.summary) {
      const conclusion = element('span', run.summary)
      conclusion.className = 'history-conclusion'
      summary.append(conclusion)
    }
    const times = [run.started_at && '启动 ' + formatTime(run.started_at),
      run.release_at && '放号 ' + formatTime(run.release_at),
      run.finished_at && '结束 ' + formatTime(run.finished_at)].filter(Boolean)
    const timeLine = element('p', times.join('　'))
    timeLine.className = 'hint'
    row.append(summary, timeLine)
    const body = element('div')
    const nextPage = element('button', '加载更多步骤')
    nextPage.type = 'button'
    nextPage.className = 'quiet'
    nextPage.hidden = true
    row.append(body, nextPage)
    const groups = new Map()
    let cursor = 0
    let loaded = false
    let attempts = 0
    let generalGroup

    async function loadDetails() {
      if (nextPage.disabled) return
      nextPage.disabled = true
      const response = await window.venue.historyDetails(run.id, cursor)
      nextPage.disabled = false
      if (!response.ok) {
        nextPage.hidden = false
        nextPage.textContent = '重试读取步骤'
        return
      }
      loaded = true
      for (const event of response.data.events) {
        cursor = event.seq
        const slot = event.candidate
        const court = slot && `${slot.site_id} 号场 ${slot.start}–${slot.end}`
        let group = event.attempt_id ? groups.get(event.attempt_id) : generalGroup
        if (event.attempt_id) generalGroup = null
        if (!group) {
          if (event.attempt_id) {
            const attempt = element('details')
            attempt.className = 'history-attempt'
            attempt.append(element('summary', '尝试 ' + (++attempts) + (court ? ' · ' + court : '')))
            group = element('ol')
            attempt.append(group)
            body.append(attempt)
          } else {
            group = element('ol')
            body.append(group)
            generalGroup = group
          }
          if (event.attempt_id) groups.set(event.attempt_id, group)
        }
        const detail = [formatTime(event.time).slice(11), event.detail || titles[event.state], court]
          .filter(Boolean).join('　')
        group.append(element('li', detail))
      }
      nextPage.hidden = !response.data.more
      nextPage.textContent = '加载更多步骤'
    }

    row.addEventListener('toggle', () => { if (row.open && !loaded) loadDetails() })
    nextPage.addEventListener('click', loadDetails)
    return row
  }

  async function loadRuns() {
    const current = generation
    more.disabled = true
    status.textContent = '正在读取历史…'
    const response = await window.venue.history(offset)
    if (current !== generation) return
    more.disabled = false
    if (!response.ok) {
      status.textContent = response.error
      more.hidden = false
      more.textContent = '重试'
      return
    }
    const runs = response.data.runs
    list.append(...runs.map(renderRun))
    offset += runs.length
    status.textContent = offset ? '' : '还没有抢场记录'
    more.hidden = !response.data.more
    more.textContent = '查看更多任务'
  }

  document.getElementById('open-history').addEventListener('click', () => {
    generation++
    offset = 0
    list.replaceChildren()
    more.hidden = true
    dialog.showModal()
    loadRuns()
  })
  document.getElementById('close-history').addEventListener('click', () => dialog.close())
  more.addEventListener('click', loadRuns)
}
