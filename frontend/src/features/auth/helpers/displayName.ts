import type { CurrentUser } from '../types';

/** 界面上称呼用户的名字：有 full_name 用它；没有（null、空串、只有空白）用用户名。 */
export function getDisplayName(user: Pick<CurrentUser, 'fullName' | 'username'>): string {
  return user.fullName?.trim() ? user.fullName : user.username;
}
