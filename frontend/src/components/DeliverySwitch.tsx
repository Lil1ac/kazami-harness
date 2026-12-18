import { AimOutlined, OrderedListOutlined } from '@ant-design/icons';
import type { RuntimeInputRequest } from '../runtimeTypes';

/** 运行中消息的两个实体单选项同时可见。选择仅修改草稿意图，提交仍由输入区负责。 */
export function DeliverySwitch({ value, onChange, disabled }: {
  value: RuntimeInputRequest['delivery']; // 正在编辑或重试的固定投递目标。
  onChange: (delivery: RuntimeInputRequest['delivery']) => void; // 用户改选时更新下一条输入，绝不触发发送。
  disabled: boolean; // 确认原请求期间锁定选项。
}) {
  return (
    <div className="delivery-switch" role="radiogroup" aria-label="运行中消息生效时机">
      <label title="在下一个可接收输入的执行节点补充要求">
        <input type="radio" name="delivery" value="steer" checked={value === 'steer'}
          disabled={disabled} onChange={/* 下一次安全交付时生效。 */ () => onChange('steer')} />
        <AimOutlined aria-hidden />插入当前任务
      </label>
      <label title="本轮正常完成后，按顺序开始下一轮">
        <input type="radio" name="delivery" value="next" checked={value === 'next'}
          disabled={disabled} onChange={/* 不打断当前执行。 */ () => onChange('next')} />
        <OrderedListOutlined aria-hidden />下一轮发送
      </label>
    </div>
  );
}
